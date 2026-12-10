"""
math_engine/distributed.py — Consistent Hashing Sharder & Unified 38-Engine Catalog
(Gen 6.0 Feature 132 + Cross-Pillar Registry).

100% Pure Python (`bisect`, `hashlib`) — zero external libraries.
"""
from __future__ import annotations

import bisect
from dataclasses import dataclass
import hashlib
from typing import Iterable, Optional


# ── Feature 132: Consistent Hashing Ring with Virtual Nodes ───────────────────

class ConsistentHashRing:
    """
    SHA-256 Consistent Hashing Ring for balanced background loop & NativeFlow worker sharding.
    Adding/removing a node remaps only ~1/N keys instead of all keys.
    """

    def __init__(self, nodes: Optional[Iterable[str]] = None, *, replicas: int = 64) -> None:
        self.replicas = max(8, min(256, int(replicas)))
        self._ring: list[int] = []
        self._node_map: dict[int, str] = {}
        self._nodes: set[str] = set()
        for n in nodes or ():
            self.add_node(str(n))

    @staticmethod
    def _hash_key(key: str) -> int:
        return int.from_bytes(hashlib.sha256(key.encode("utf-8")).digest()[:8], "big")

    def add_node(self, node_id: str) -> None:
        nid = str(node_id)
        if nid in self._nodes:
            return
        self._nodes.add(nid)
        for r in range(self.replicas):
            h = self._hash_key(f"{nid}#v{r}")
            if h not in self._node_map:
                bisect.insort(self._ring, h)
                self._node_map[h] = nid

    def remove_node(self, node_id: str) -> None:
        nid = str(node_id)
        if nid not in self._nodes:
            return
        self._nodes.discard(nid)
        for r in range(self.replicas):
            h = self._hash_key(f"{nid}#v{r}")
            if self._node_map.get(h) == nid:
                del self._node_map[h]
                idx = bisect.bisect_left(self._ring, h)
                if idx < len(self._ring) and self._ring[idx] == h:
                    self._ring.pop(idx)

    def get_node(self, key: str) -> Optional[str]:
        if not self._ring:
            return None
        h = self._hash_key(str(key))
        idx = bisect.bisect_left(self._ring, h)
        if idx == len(self._ring):
            idx = 0
        return self._node_map[self._ring[idx]]

    def distribution(self, keys: Iterable[str]) -> dict[str, int]:
        counts: dict[str, int] = {n: 0 for n in sorted(self._nodes)}
        for k in keys:
            target = self.get_node(str(k))
            if target is not None:
                counts[target] = counts.get(target, 0) + 1
        return counts


# ── Unified 38-Engine Applied Math & OR Catalog (Features 99–136) ─────────────

@dataclass(frozen=True)
class MathEngineEntry:
    feature_id: int
    name: str
    module: str
    command: str


MATH_ENGINE_CATALOG: tuple[MathEngineEntry, ...] = (
    MathEngineEntry(99, "WSJF + Exponential Urgency Decay", "math_engine.optimization", "/optimize score"),
    MathEngineEntry(100, "0-1 Knapsack DP & Moore-Hodgson O(n log n)", "math_engine.optimization", "/optimize schedule"),
    MathEngineEntry(101, "PERT 3-Point Beta & Probabilistic CP (erf)", "math_engine.statistics", "/optimize risk"),
    MathEngineEntry(102, "Little's Law & Erlang-C Queueing WIP", "math_engine.optimization", "/optimize wip"),
    MathEngineEntry(103, "Bayesian Conjugate Bias Calibrator", "forecasting.math_engines", "/optimize score"),
    MathEngineEntry(104, "Holt-Winters Triple Exponential Smoothing", "forecasting.math_engines", "/forecast drift"),
    MathEngineEntry(105, "Modified Z-Score (MAD) & Page's CUSUM", "analytics.math_stats", "/forecast drift"),
    MathEngineEntry(106, "Shannon Entropy Context-Switching Index", "math_engine.statistics", "/optimize entropy"),
    MathEngineEntry(107, "Jain's Fairness Index & Gini Coefficient", "visualization.studio_math", "/optimize balance"),
    MathEngineEntry(108, "Hungarian Algorithm (Kuhn-Munkres O(n^3))", "native_flow.math_nodes", "/optimize assign"),
    MathEngineEntry(109, "PageRank & Brandes Betweenness Centrality", "portal.graph_math", "/optimize centrality"),
    MathEngineEntry(110, "Reciprocal Rank Fusion (RRF) & BM25+", "search_recommendation.local_nlp", "/search"),
    MathEngineEntry(111, "MinHash & LSH Sub-Linear Dedup", "heuristics.dedup", "/bulk merge"),
    MathEngineEntry(112, "OLS Linear Regression & R^2 Projector", "goals_habits.math_stats", "/goal status"),
    MathEngineEntry(113, "Wilson Score Lower Bound Rating", "gamification.math_engines", "/league"),
    MathEngineEntry(114, "Elo / Glicko-2 & Sigmoid Anti-Inflation", "math_engine.statistics", "/duel"),
    MathEngineEntry(115, "Ebbinghaus Decay & SM-2+ Freshness Radar", "math_engine.statistics", "/optimize risk"),
    MathEngineEntry(116, "Circadian Cosinor Harmonic Regression", "analytics.math_stats", "/analytics peak-hours"),
    MathEngineEntry(117, "Streaming P^2 Quantiles & Bloom Filter", "analytics.math_stats", "/monitoring profiler"),
    MathEngineEntry(118, "AIMD Backpressure & Token-Bucket Control", "monitoring.profiler", "/monitoring profiler"),
    MathEngineEntry(119, "Absorbing Markov Chain Lifecycle Predictor", "forecasting.math_engines", "/optimize markov"),
    MathEngineEntry(120, "Thompson Sampling & UCB1 Bandit", "search_recommendation.adaptive_weights", "/recommend tasks"),
    MathEngineEntry(121, "2D State-Space Kalman Velocity Tracker", "forecasting.math_engines", "/forecast drift"),
    MathEngineEntry(122, "Kaplan-Meier Survival & Weibull Hazard", "math_engine.statistics", "/optimize risk"),
    MathEngineEntry(123, "Shapley Value Game-Theory Allocator", "gamification.math_engines", "/quest boss"),
    MathEngineEntry(124, "KL Divergence & Jensen-Shannon Drift", "forecasting.math_engines", "/optimize calibrate"),
    MathEngineEntry(125, "Simulated Annealing & 2-Opt Week Planner", "math_engine.optimization", "/optimize weekplan"),
    MathEngineEntry(126, "Poisson Non-Homogeneous Interrupt Buffer", "forecasting.math_engines", "/workload contention"),
    MathEngineEntry(127, "Schulze Beatpath & Bradley-Terry MLE", "discord_native.vote_engine", "/vote create"),
    MathEngineEntry(128, "Louvain Modularity Community Detection", "portal.graph_math", "/optimize centrality"),
    MathEngineEntry(129, "Spearman Rank Correlation & t-Screener", "math_engine.statistics", "/analytics wrapped"),
    MathEngineEntry(130, "Brier Score & Reliability Self-Auditor", "forecasting.math_engines", "/optimize calibrate"),
    MathEngineEntry(131, "4D Pareto Frontier (NSGA-II Layer 0)", "math_engine.optimization", "/optimize pareto"),
    MathEngineEntry(132, "Count-Min Sketch & Consistent Hash Ring", "math_engine.distributed", "/optimize calibrate"),
    MathEngineEntry(133, "24/7 Self-Calibrating Survival Watchdog", "math_engine.autonomous", "24/7 Daemon"),
    MathEngineEntry(134, "2-Sample KS & 1D Wasserstein Drift Guard", "math_engine.statistics", "/optimize calibrate"),
    MathEngineEntry(135, "Fractional Capacity LP & Skill Affinity", "math_engine.optimization", "/optimize assign"),
    MathEngineEntry(136, "Unified 38-Engine Math Facade", "math_engine", "/optimize calibrate"),
)
