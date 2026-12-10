"""
monitoring/profiler.py — Live Query Profiler & Adaptive Backpressure Telemetry
(Gen 6.0 Feature 67 — /monitoring profiler).

Mathematical Engines (100% Pure Python, O(1) bounded memory):
  - Feature 117: Streaming P² Quantile Estimator (reused from analytics.math_stats)
                 tracking P50 / P95 / P99 command latency
  - Feature 132: Count-Min Sketch (width=256, depth=4) for Heavy-Hitter commands & tables
  - Feature 118: AIMD Adaptive Backpressure Controller (Additive Increase / Multiplicative Decrease)
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
from threading import Lock
from typing import Any

from analytics.math_stats import P2QuantileEstimator


# ── Feature 132: Count-Min Sketch Heavy-Hitter Estimator ──────────────────────

class CountMinSketch:
    """
    Fixed-memory O(1) frequency sketch (Cormode & Muthukrishnan, 2005).
    Guaranteed point-estimate >= true count with bounded overestimation error.
    """

    def __init__(self, width: int = 256, depth: int = 4) -> None:
        self.width = max(16, int(width))
        self.depth = max(2, int(depth))
        self._tables: list[list[int]] = [[0] * self.width for _ in range(self.depth)]
        self._total: int = 0
        self._known_keys: set[str] = set()
        self._max_keys = 500

    def _hash_idx(self, key: str, row: int) -> int:
        digest = hashlib.blake2b(
            f"{row}:{key}".encode("utf-8"),
            digest_size=8,
        ).digest()
        return int.from_bytes(digest, "big") % self.width

    def add(self, key: str, count: int = 1) -> None:
        k = str(key or "").strip()
        if not k or count <= 0:
            return
        for r in range(self.depth):
            self._tables[r][self._hash_idx(k, r)] += count
        self._total += count
        if len(self._known_keys) < self._max_keys:
            self._known_keys.add(k)

    def estimate(self, key: str) -> int:
        k = str(key or "").strip()
        if not k:
            return 0
        return min(self._tables[r][self._hash_idx(k, r)] for r in range(self.depth))

    def heavy_hitters(self, top_k: int = 8) -> list[tuple[str, int]]:
        scored = [(k, self.estimate(k)) for k in self._known_keys]
        scored.sort(key=lambda pair: (-pair[1], pair[0]))
        return scored[: max(1, int(top_k))]

    @property
    def total(self) -> int:
        return self._total


# ── Feature 118: AIMD Adaptive Backpressure Controller ────────────────────────

@dataclass
class AIMDSnapshot:
    cwnd: float
    min_cwnd: float
    max_cwnd: float
    target_p95_ms: float
    congestion_events: int
    healthy_events: int
    pressure_state: str  # NOMINAL | ELEVATED | THROTTLED


class AIMDController:
    """
    TCP-style Additive Increase / Multiplicative Decrease (AIMD) concurrency controller:
      - Healthy latency (<= target_p95_ms and ok): cwnd = min(max_cwnd, cwnd + add_step / max(1, cwnd))
      - Congestion / Error:                        cwnd = max(min_cwnd, cwnd * mult_beta)
    """

    def __init__(
        self,
        *,
        initial_cwnd: float = 32.0,
        min_cwnd: float = 4.0,
        max_cwnd: float = 128.0,
        add_step: float = 2.0,
        mult_beta: float = 0.5,
        target_p95_ms: float = 250.0,
    ) -> None:
        self.min_cwnd = float(min_cwnd)
        self.max_cwnd = float(max_cwnd)
        self.cwnd = max(self.min_cwnd, min(self.max_cwnd, float(initial_cwnd)))
        self.add_step = float(add_step)
        self.mult_beta = max(0.1, min(0.95, float(mult_beta)))
        self.target_p95_ms = float(target_p95_ms)
        self.congestion_events = 0
        self.healthy_events = 0

    def observe(self, latency_ms: float, *, error: bool = False) -> float:
        if error or float(latency_ms) > self.target_p95_ms:
            self.congestion_events += 1
            self.cwnd = max(self.min_cwnd, round(self.cwnd * self.mult_beta, 2))
        else:
            self.healthy_events += 1
            inc = self.add_step / max(1.0, self.cwnd * 0.25)
            self.cwnd = min(self.max_cwnd, round(self.cwnd + inc, 2))
        return self.cwnd

    def snapshot(self) -> AIMDSnapshot:
        ratio = (self.cwnd - self.min_cwnd) / max(1.0, self.max_cwnd - self.min_cwnd)
        if ratio >= 0.45:
            state = "NOMINAL"
        elif ratio >= 0.15:
            state = "ELEVATED"
        else:
            state = "THROTTLED"
        return AIMDSnapshot(
            cwnd=round(self.cwnd, 1),
            min_cwnd=self.min_cwnd,
            max_cwnd=self.max_cwnd,
            target_p95_ms=self.target_p95_ms,
            congestion_events=self.congestion_events,
            healthy_events=self.healthy_events,
            pressure_state=state,
        )


# ── Unified Live Query & Command Profiler ─────────────────────────────────────

class _LatencyTriplet:
    """Streaming P50 / P95 / P99 wrapper backed by three O(1) P² quantile estimators."""

    __slots__ = ("p50", "p95", "p99", "count", "errors", "max_ms")

    def __init__(self) -> None:
        self.p50 = P2QuantileEstimator(0.50)
        self.p95 = P2QuantileEstimator(0.95)
        self.p99 = P2QuantileEstimator(0.99)
        self.count = 0
        self.errors = 0
        self.max_ms = 0.0

    def update(self, ms: float, *, success: bool = True) -> None:
        val = max(0.0, float(ms))
        self.p50.update(val)
        self.p95.update(val)
        self.p99.update(val)
        self.count += 1
        if not success:
            self.errors += 1
        if val > self.max_ms:
            self.max_ms = val

    def summary(self) -> dict[str, Any]:
        v50 = round(self.p50.value, 1)
        v95 = round(max(v50, self.p95.value), 1)
        v99 = round(max(v95, self.p99.value), 1)
        return {
            "count": self.count,
            "errors": self.errors,
            "p50_ms": v50,
            "p95_ms": v95,
            "p99_ms": v99,
            "max_ms": round(self.max_ms, 1),
        }


class LiveQueryProfiler:
    """In-process O(1)-memory profiler combining P² Quantiles, Count-Min Sketch & AIMD."""

    def __init__(self) -> None:
        self._lock = Lock()
        self._global = _LatencyTriplet()
        self._per_cmd: dict[str, _LatencyTriplet] = {}
        self._cmd_sketch = CountMinSketch(width=256, depth=4)
        self._aimd = AIMDController()
        self._max_cmds = 200

    def record_command(self, name: str, latency_ms: float, *, success: bool = True) -> None:
        cmd = str(name or "unknown").strip()[:64]
        val = max(0.0, float(latency_ms))
        with self._lock:
            self._global.update(val, success=success)
            self._cmd_sketch.add(cmd, 1)
            self._aimd.observe(val, error=(not success))
            bucket = self._per_cmd.get(cmd)
            if bucket is None:
                if len(self._per_cmd) < self._max_cmds:
                    bucket = _LatencyTriplet()
                    self._per_cmd[cmd] = bucket
            if bucket is not None:
                bucket.update(val, success=success)

    def snapshot(self, *, top_n: int = 6) -> dict[str, Any]:
        with self._lock:
            global_stats = self._global.summary()
            per_cmd_rows = [
                {"command": cmd, **tri.summary()}
                for cmd, tri in self._per_cmd.items()
            ]
            per_cmd_rows.sort(key=lambda r: (-r["p95_ms"], -r["count"]))
            heavy = self._cmd_sketch.heavy_hitters(top_k=top_n)
            aimd_snap = self._aimd.snapshot()

        return {
            "global": global_stats,
            "slowest_commands": per_cmd_rows[:top_n],
            "heavy_hitters": heavy,
            "aimd": aimd_snap,
        }


# Singleton instance wired into monitoring/commands_log.py & /monitoring profiler
query_profiler = LiveQueryProfiler()
