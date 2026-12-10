"""
analytics/math_stats.py — Pure Python Statistical & Signal Processing Engines (Gen 6.0)

Zero third-party dependencies (Python stdlib `math` only):
  - Feature 116: Cosinor Harmonic Regression (2-Harmonic Circadian Model on 24h grid)
  - Feature 117: Streaming P² Quantile Estimator (Jain & Chlamtac 1985, O(1) memory)
  - Feature 105: Robust Outlier Detection via Modified Z-Score / MAD (Iglewicz & Hoaglin 1993)
"""
from __future__ import annotations

from dataclasses import dataclass
import math
from typing import Optional, Sequence

from analytics.models import CosinorFit, GoldenWindow

_TWO_PI = 2.0 * math.pi
_OMEGA_24H = _TWO_PI / 24.0
_MAD_CONSISTENCY = 0.6744897501960817  # Phi^-1(0.75) for normal distribution
_MEAN_AD_FACTOR = 1.2533141373155001   # sqrt(pi / 2) for MeanAD fallback


# ─────────────────────────────────────────────────────────────────────────────
# Feature 116: Cosinor Harmonic Regression (24-Hour Circadian Rhythm)
# ─────────────────────────────────────────────────────────────────────────────

def fit_cosinor_24h(
    hourly_scores: Sequence[float],
    *,
    sample_size: Optional[int] = None,
    window_hours: int = 3,
    shrinkage_prior: float = 4.0,
) -> CosinorFit:
    """
    Fits a 2-harmonic Cosinor model to 24 hourly productivity scores (hours 0..23):

        y(h) = M + A1 * cos(w*h - phi1) + A2 * cos(2*w*h - phi2),   w = 2*pi / 24

    Because h = 0..23 is a uniform circular grid, the Fourier basis
    {1, cos(wh), sin(wh), cos(2wh), sin(2wh)} is strictly orthogonal, giving
    an exact closed-form OLS solution in O(24) with zero matrix inversion error.

    When `sample_size` is provided and small (< 10), harmonic amplitudes are
    gently shrunk toward the mesor M using Empirical Bayes weight
    n / (n + shrinkage_prior) to avoid overfitting sparse user histories.
    """
    if len(hourly_scores) != 24:
        raise ValueError(f"hourly_scores must have exactly 24 elements, got {len(hourly_scores)}")

    ys = [float(v) if math.isfinite(float(v)) and float(v) > 0.0 else 0.0 for v in hourly_scores]
    total_y = sum(ys)

    if total_y <= 0.0:
        return CosinorFit(
            mesor=0.0,
            amplitude_1=0.0,
            acrophase_1_rad=0.0,
            amplitude_2=0.0,
            acrophase_2_rad=0.0,
            fitted_curve=[0.0] * 24,
            r_squared=0.0,
            peak_hour=9,
            trough_hour=3,
            golden_windows=[],
            shrinkage_weight=0.0,
        )

    mesor = total_y / 24.0

    # Exact orthogonal Fourier projections for harmonics k = 1 (24h) and k = 2 (12h)
    beta_1 = sum(ys[h] * math.cos(_OMEGA_24H * h) for h in range(24)) / 12.0
    gamma_1 = sum(ys[h] * math.sin(_OMEGA_24H * h) for h in range(24)) / 12.0
    beta_2 = sum(ys[h] * math.cos(2.0 * _OMEGA_24H * h) for h in range(24)) / 12.0
    gamma_2 = sum(ys[h] * math.sin(2.0 * _OMEGA_24H * h) for h in range(24)) / 12.0

    raw_a1 = math.hypot(beta_1, gamma_1)
    phi_1 = math.atan2(gamma_1, beta_1) % _TWO_PI
    raw_a2 = math.hypot(beta_2, gamma_2)
    phi_2 = math.atan2(gamma_2, beta_2) % _TWO_PI

    # Empirical Bayes shrinkage only for genuinely sparse histories (< 10 events)
    if sample_size is not None and 0 < sample_size < 10 and shrinkage_prior > 0.0:
        weight = float(sample_size) / (float(sample_size) + float(shrinkage_prior))
    else:
        weight = 1.0

    a1 = raw_a1 * weight
    a2 = raw_a2 * weight

    unclamped_raw = [
        mesor
        + raw_a1 * math.cos(_OMEGA_24H * h - phi_1)
        + raw_a2 * math.cos(2.0 * _OMEGA_24H * h - phi_2)
        for h in range(24)
    ]
    fitted_curve = [
        max(
            0.0,
            mesor
            + a1 * math.cos(_OMEGA_24H * h - phi_1)
            + a2 * math.cos(2.0 * _OMEGA_24H * h - phi_2),
        )
        for h in range(24)
    ]

    # Goodness-of-fit R² against the orthogonal OLS model
    tss = sum((ys[h] - mesor) ** 2 for h in range(24))
    sse = sum((ys[h] - unclamped_raw[h]) ** 2 for h in range(24))
    if tss > 1e-12:
        r_squared = max(0.0, min(1.0, 1.0 - (sse / tss)))
    else:
        r_squared = 0.0

    peak_hour = max(range(24), key=lambda h: (fitted_curve[h], ys[h]))
    trough_hour = min(range(24), key=lambda h: (fitted_curve[h], ys[h]))

    # Extract top 2 non-overlapping contiguous Golden Focus Windows (circular over 24h)
    w_len = max(1, min(6, int(window_hours)))
    curve_sum = sum(fitted_curve) or 1.0
    candidates: list[tuple[float, int]] = []
    for start in range(24):
        w_sum = sum(fitted_curve[(start + offset) % 24] for offset in range(w_len))
        candidates.append((w_sum / w_len, start))
    candidates.sort(key=lambda item: item[0], reverse=True)

    golden_windows: list[GoldenWindow] = []
    used_hours: set[int] = set()
    for avg_score, start in candidates:
        if avg_score <= 0.0:
            break
        block_hours = {(start + offset) % 24 for offset in range(w_len)}
        if block_hours & used_hours:
            continue
        used_hours.update(block_hours)
        share_pct = min(100.0, (avg_score * w_len / curve_sum) * 100.0)
        golden_windows.append(
            GoldenWindow(
                start_hour=start,
                end_hour=(start + w_len) % 24,
                avg_score=round(avg_score, 3),
                share_percent=round(share_pct, 1),
            )
        )
        if len(golden_windows) >= 2:
            break

    return CosinorFit(
        mesor=round(mesor, 4),
        amplitude_1=round(a1, 4),
        acrophase_1_rad=round(phi_1, 4),
        amplitude_2=round(a2, 4),
        acrophase_2_rad=round(phi_2, 4),
        fitted_curve=[round(v, 4) for v in fitted_curve],
        r_squared=round(r_squared, 4),
        peak_hour=peak_hour,
        trough_hour=trough_hour,
        golden_windows=golden_windows,
        shrinkage_weight=round(weight, 4),
    )


# ─────────────────────────────────────────────────────────────────────────────
# Feature 117: Streaming P² Quantile Estimator (Jain & Chlamtac 1985)
# ─────────────────────────────────────────────────────────────────────────────

class P2QuantileEstimator:
    """
    O(1)-memory streaming p-quantile estimator using piecewise-parabolic (P²)
    marker adjustment (Jain & Chlamtac, Comm. ACM 1985).

    For tiny streams (N < 5), falls back to exact linear interpolation over the
    initial buffer so small sample sizes remain exact.
    """

    def __init__(self, p: float) -> None:
        if not (0.0 < p < 1.0):
            raise ValueError(f"Quantile p must be in (0, 1), got {p}")
        self.p: float = float(p)
        self._buffer: list[float] = []
        self._count: int = 0
        self._q: list[float] = []
        self._n: list[int] = []
        self._np: list[float] = []
        self._dn: list[float] = [0.0, self.p / 2.0, self.p, (1.0 + self.p) / 2.0, 1.0]

    @property
    def count(self) -> int:
        return self._count

    def update(self, x: float) -> None:
        """Ingest one finite scalar observation in O(1) time."""
        val = float(x)
        if not math.isfinite(val):
            return

        self._count += 1
        if self._count <= 5:
            self._buffer.append(val)
            if self._count == 5:
                self._buffer.sort()
                self._q = list(self._buffer)
                self._n = [1, 2, 3, 4, 5]
                self._np = [
                    1.0,
                    1.0 + 2.0 * self.p,
                    1.0 + 4.0 * self.p,
                    3.0 + 2.0 * self.p,
                    5.0,
                ]
            return

        q = self._q
        n = self._n
        np_ = self._np
        dn = self._dn

        # 1. Locate cell k and update min/max markers
        if val < q[0]:
            q[0] = val
            k = 0
        elif val < q[1]:
            k = 0
        elif val < q[2]:
            k = 1
        elif val < q[3]:
            k = 2
        elif val <= q[4]:
            k = 3
        else:
            q[4] = val
            k = 3

        # 2. Increment positions of markers k+1..4
        for i in range(k + 1, 5):
            n[i] += 1

        # 3. Update desired marker positions
        for i in range(5):
            np_[i] += dn[i]

        # 4. Adjust interior markers i = 1, 2, 3 using parabolic (or linear) formula
        for i in (1, 2, 3):
            d = np_[i] - n[i]
            if (d >= 1.0 and n[i + 1] - n[i] > 1) or (d <= -1.0 and n[i - 1] - n[i] < -1):
                sign = 1 if d >= 0.0 else -1
                q_parabolic = self._parabolic(i, sign)
                if q[i - 1] < q_parabolic < q[i + 1]:
                    q[i] = q_parabolic
                else:
                    q[i] = self._linear(i, sign)
                n[i] += sign

    def _parabolic(self, i: int, d: int) -> float:
        q = self._q
        n = self._n
        denom = float(n[i + 1] - n[i - 1])
        if denom == 0.0:
            return q[i]
        term1 = (n[i] - n[i - 1] + d) * (q[i + 1] - q[i]) / float(n[i + 1] - n[i])
        term2 = (n[i + 1] - n[i] - d) * (q[i] - q[i - 1]) / float(n[i] - n[i - 1])
        return q[i] + (float(d) / denom) * (term1 + term2)

    def _linear(self, i: int, d: int) -> float:
        q = self._q
        n = self._n
        denom = float(n[i + d] - n[i])
        if denom == 0.0:
            return q[i]
        return q[i] + float(d) * (q[i + d] - q[i]) / denom

    @property
    def value(self) -> float:
        """Current quantile estimate (exact linear interpolation when N < 5)."""
        if self._count == 0:
            return 0.0
        if self._count < 5:
            return _exact_quantile(self._buffer, self.p)
        return self._q[2]


def _exact_quantile(values: Sequence[float], p: float) -> float:
    """Exact linear-interpolated quantile for tiny buffers (N < 5) and median."""
    if not values:
        return 0.0
    s = sorted(values)
    n = len(s)
    if n == 1:
        return s[0]
    pos = p * (n - 1)
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return s[lo]
    frac = pos - lo
    return s[lo] + frac * (s[hi] - s[lo])


def compute_p2_quantiles(values: Sequence[float]) -> tuple[float, float, float]:
    """
    Streams values in arrival order through three independent P² estimators
    for (P50, P85, P95), guaranteeing monotonicity P50 <= P85 <= P95.
    """
    est_50 = P2QuantileEstimator(0.50)
    est_85 = P2QuantileEstimator(0.85)
    est_95 = P2QuantileEstimator(0.95)
    for v in values:
        est_50.update(v)
        est_85.update(v)
        est_95.update(v)

    if est_50.count == 0:
        return (0.0, 0.0, 0.0)

    p50 = est_50.value
    p85 = max(p50, est_85.value)
    p95 = max(p85, est_95.value)
    return (round(p50, 2), round(p85, 2), round(p95, 2))


# ─────────────────────────────────────────────────────────────────────────────
# Feature 105: Robust Outlier Detection via Modified Z-Score / MAD
# ─────────────────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class MadOutlierResult:
    """Result of robust Modified Z-Score / MAD anomaly detection."""

    median:          float
    mad:             float
    scores:          list[float]
    outlier_indices: list[int]


def detect_mad_outliers(
    values: Sequence[float],
    *,
    threshold: float = 3.5,
    two_sided: bool = False,
) -> MadOutlierResult:
    """
    Detects statistical outliers using Iglewicz & Hoaglin (1993) Modified Z-Score:

        M_i = 0.6745 * (x_i - median(X)) / MAD,   MAD = median(|x_i - median(X)|)

    Handles MAD == 0 (when >50% of values are identical) gracefully using the
    Mean Absolute Deviation fallback (1.253314 * MeanAD) so constant or heavily
    tied series never divide by zero.

    Args:
        values: Numeric observations.
        threshold: Cutoff for outlier flagging (default 3.5 per Iglewicz & Hoaglin).
        two_sided: If False (default for Cycle/Lead Time control charts), flags only
                   high-latency bottlenecks (M_i > threshold). If True, flags |M_i| > threshold.
    """
    clean = [float(v) if math.isfinite(float(v)) else 0.0 for v in values]
    n = len(clean)
    if n == 0:
        return MadOutlierResult(median=0.0, mad=0.0, scores=[], outlier_indices=[])

    med = _exact_quantile(clean, 0.5)
    abs_devs = [abs(x - med) for x in clean]
    mad = _exact_quantile(abs_devs, 0.5)

    if mad > 1e-12:
        scores = [(_MAD_CONSISTENCY * (x - med)) / mad for x in clean]
    else:
        mean_ad = sum(abs_devs) / float(n)
        if mean_ad > 1e-12:
            denom = _MEAN_AD_FACTOR * mean_ad
            scores = [(x - med) / denom for x in clean]
        else:
            scores = [0.0] * n

    if two_sided:
        outliers = [i for i, z in enumerate(scores) if abs(z) > threshold]
    else:
        outliers = [i for i, z in enumerate(scores) if z > threshold]

    return MadOutlierResult(
        median=round(med, 2),
        mad=round(mad, 2),
        scores=[round(z, 3) for z in scores],
        outlier_indices=outliers,
    )
