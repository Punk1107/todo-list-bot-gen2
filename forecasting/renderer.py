"""
forecasting/renderer.py — Pure Python Pillow High-DPI Forecasting Charts (Gen 6.0 Pillar 2)

Zero external chart APIs. Renders in-memory PNG BytesIO buffers in < 80ms:
  1. render_monte_carlo_histogram — 10,000-trial Completion Distribution + CDF + P50/P80/P95 + Brier
  2. render_drift_control_chart   — Dual-panel EWMA/Kalman/Holt-Winters + Page's CUSUM Control Chart
  3. render_contention_chart      — 7-14 Day Cross-Project Workload Contention + Poisson Buffer Chart
"""
from __future__ import annotations

import io
import re

from PIL import Image, ImageDraw, ImageFont

from forecasting.models import (
    MonteCarloResult,
    VelocityDriftResult,
    WorkloadContentionReport,
)

# Discord Dark Theme Palette
_BG         = (30, 31, 34)       # #1E1F22
_CARD       = (43, 45, 49)       # #2B2D31
_CARD_INNER = (35, 37, 41)       # #232529
_BORDER     = (56, 58, 64)       # #383A40
_GRID       = (53, 55, 60)       # #35373C
_TEXT       = (242, 243, 245)    # #F2F3F5
_SUBTEXT    = (148, 155, 164)    # #949BA4
_MUTED      = (110, 116, 126)    # #6E747E

_BLURPLE    = (88, 101, 242)     # #5865F2
_MINT       = (87, 242, 135)     # #57F287
_AMBER      = (254, 231, 92)     # #FEE75C
_ORANGE     = (230, 126, 34)     # #E67E22
_RED        = (237, 66, 69)      # #ED4245
_CYAN       = (0, 196, 204)      # #00C4CC
_PURPLE     = (155, 89, 182)     # #9B59B6

_FONT_CACHE: dict[int, ImageFont.ImageFont | ImageFont.FreeTypeFont] = {}
_NON_ASCII_RE = re.compile(r"[^\x20-\x7E]+")


def _font(size: int = 13) -> ImageFont.ImageFont | ImageFont.FreeTypeFont:
    cached = _FONT_CACHE.get(size)
    if cached is not None:
        return cached
    try:
        f = ImageFont.load_default(size=size)
    except TypeError:  # pragma: no cover
        f = ImageFont.load_default()
    _FONT_CACHE[size] = f
    return f


def _ascii(text: str, max_len: int = 36, fallback: str = "Scope") -> str:
    cleaned = _NON_ASCII_RE.sub("", str(text or "")).strip()
    if not cleaned:
        cleaned = fallback
    if len(cleaned) > max_len:
        return cleaned[: max(1, max_len - 2)].rstrip() + ".."
    return cleaned


def _card(draw: ImageDraw.ImageDraw, box: tuple[int, int, int, int], fill=_CARD, radius: int = 10) -> None:
    draw.rounded_rectangle(box, radius=radius, fill=fill, outline=_BORDER, width=1)


def _dashed_vline(draw: ImageDraw.ImageDraw, x: int, y0: int, y1: int, color: tuple[int, int, int], width: int = 2) -> None:
    y = y0
    while y < y1:
        draw.line([(x, y), (x, min(y + 6, y1))], fill=color, width=width)
        y += 10


def _dashed_hline(draw: ImageDraw.ImageDraw, x0: int, x1: int, y: int, color: tuple[int, int, int], width: int = 2) -> None:
    x = x0
    while x < x1:
        draw.line([(x, y), (min(x + 7, x1), y)], fill=color, width=width)
        x += 12


# ─────────────────────────────────────────────────────────────────────────────
# 1. Monte Carlo Completion Distribution Histogram + CDF PNG (920 x 520)
# ─────────────────────────────────────────────────────────────────────────────

def render_monte_carlo_histogram(
    sim: MonteCarloResult,
    title: str | None = None,
) -> io.BytesIO:
    """Renders 10,000-trial Monte Carlo Histogram + CDF curve + P50/P80/P95 markers."""
    W, H = 920, 520
    with Image.new("RGBA", (W, H), _BG) as img:
        draw = ImageDraw.Draw(img)

        f_title = _font(18)
        f_hdr   = _font(13)
        f_sm    = _font(11)

        scope_txt = _ascii(title or sim.scope_label, max_len=40, fallback="Backlog")

        # Header
        _card(draw, (18, 14, W - 18, 76), radius=12)
        draw.rectangle((18, 22, 24, 68), fill=_BLURPLE)
        draw.text((36, 20), f"MONTE CARLO FORECAST ({sim.trials:,} TRIALS)  |  {scope_txt}", fill=_TEXT, font=f_title)
        brier_txt = f"Brier: {sim.brier.brier_score:.3f} ({sim.brier.rating})" if sim.brier.sample_size > 0 else "Brier: Calibrating"
        sub = (
            f"Scope: {sim.remaining_units:.1f} {sim.mode} (Markov eff: {sim.effective_units:.1f})  |  "
            f"Avg: {sim.avg_daily_throughput:.2f}/day  |  {brier_txt}  |  {sim.runtime_ms:.1f}ms"
        )
        draw.text((36, 48), sub, fill=_SUBTEXT, font=f_sm)

        # Plot Card
        _card(draw, (18, 88, W - 18, H - 78), radius=12)
        pl, pr, pt, pb = 74, W - 64, 120, H - 112
        pw, ph = pr - pl, pb - pt

        bins = sim.histogram_bins
        if not bins or sim.remaining_units <= 0.0:
            msg = "All tasks already completed! 100% probability of immediate finish."
            mb = draw.textbbox((0, 0), msg, font=f_hdr)
            draw.text(((pl + pr) // 2 - (mb[2] - mb[0]) // 2, (pt + pb) // 2 - 8), msg, fill=_MINT, font=f_hdr)
        else:
            max_cnt = max(1, max(c for _, c in bins))
            min_day = bins[0][0]
            max_day = max(min_day + 1, bins[-1][0], sim.p95_days)
            day_span = float(max(1, max_day - min_day))

            # Horizontal grid lines (Left = trial %, Right = CDF %)
            for step in range(5):
                frac = step / 4.0
                yp = int(pb - frac * ph)
                draw.line([(pl, yp), (pr, yp)], fill=_GRID, width=1)
                pct_cnt = (max_cnt * frac / sim.trials) * 100.0
                draw.text((26, yp - 6), f"{pct_cnt:4.1f}%", fill=_SUBTEXT, font=f_sm)
                draw.text((pr + 8, yp - 6), f"{int(frac * 100):3d}%", fill=_CYAN, font=f_sm)

            # Histogram bars
            slot_w = pw / float(max(1, len(bins)))
            bar_w = max(6, int(slot_w * 0.72))
            for idx, (b_day, cnt) in enumerate(bins):
                cx = int(pl + ((b_day - min_day) / day_span) * pw) if len(bins) > 1 else (pl + pr) // 2
                bx1 = max(pl, cx - bar_w // 2)
                bx2 = min(pr, cx + bar_w // 2)
                bh = int((cnt / float(max_cnt)) * ph)
                by1 = pb - bh
                if b_day <= sim.p50_days:
                    col = _MINT
                elif b_day <= sim.p80_days:
                    col = _BLURPLE
                elif b_day <= sim.p95_days:
                    col = _AMBER
                else:
                    col = _RED
                draw.rounded_rectangle((bx1, by1, bx2, pb), radius=3, fill=col)

            # Cumulative Probability (CDF) S-Curve overlay
            cdf_pts = []
            for b_day, cum_p in sim.cdf_points:
                x = int(pl + ((b_day - min_day) / day_span) * pw) if len(bins) > 1 else (pl + pr) // 2
                y = int(pb - cum_p * ph)
                cdf_pts.append((x, y))
            for i in range(len(cdf_pts) - 1):
                draw.line([cdf_pts[i], cdf_pts[i + 1]], fill=_CYAN, width=2)

            # Percentile vertical markers
            markers = [
                (f"P50 ({sim.p50_days}d)", sim.p50_days, _MINT),
                (f"P80 ({sim.p80_days}d)", sim.p80_days, _AMBER),
                (f"P95 ({sim.p95_days}d)", sim.p95_days, _RED),
            ]
            used_xs: list[int] = []
            for lbl, d_val, col in markers:
                x = int(pl + (min(max_day, max(min_day, d_val)) - min_day) / day_span * pw)
                _dashed_vline(draw, x, pt, pb, col, width=2)
                ly = pt - 18
                for px in used_xs:
                    if abs(x - px) < 62:
                        ly -= 14
                used_xs.append(x)
                draw.text((max(pl, min(pr - 66, x - 20)), max(92, ly)), lbl, fill=col, font=f_sm)

            # X-axis labels
            tick_count = min(6, len(bins))
            for i in range(tick_count):
                frac = i / float(max(1, tick_count - 1))
                d_val = int(round(min_day + frac * day_span))
                x = int(pl + frac * pw)
                draw.line([(x, pb), (x, pb + 4)], fill=_SUBTEXT, width=1)
                dlbl = f"+{d_val}d"
                db = draw.textbbox((0, 0), dlbl, font=f_sm)
                draw.text((x - (db[2] - db[0]) // 2, pb + 8), dlbl, fill=_SUBTEXT, font=f_sm)

        # Bottom Summary Cards
        _card(draw, (18, H - 68, W - 18, H - 24), radius=8)
        hit_str = f"Target Hit: {sim.target_hit_prob * 100:.1f}% ({sim.target_date})" if sim.target_hit_prob is not None else "No target deadline set"
        draw.text(
            (32, H - 55),
            f"P50: {sim.p50_date.isoformat()} (+{sim.p50_days}d)   |   "
            f"P80: {sim.p80_date.isoformat()} (+{sim.p80_days}d)   |   "
            f"P95: {sim.p95_date.isoformat()} (+{sim.p95_days}d)   |   {hit_str}",
            fill=_TEXT,
            font=f_sm,
        )
        draw.text(
            (22, H - 18),
            "PERT Beta (F101) + Absorbing Markov Chain (F119) + Brier Score Calibration (F130)",
            fill=_MUTED,
            font=f_sm,
        )

        buf = io.BytesIO()
        img.save(buf, format="PNG")
        buf.seek(0)
        return buf


# ─────────────────────────────────────────────────────────────────────────────
# 2. EWMA + Kalman + Holt-Winters + Page's CUSUM Drift Control Chart (920 x 540)
# ─────────────────────────────────────────────────────────────────────────────

def render_drift_control_chart(
    drift: VelocityDriftResult,
    title: str | None = None,
) -> io.BytesIO:
    """Renders dual-panel Velocity Drift & Scope Creep Control Chart."""
    W, H = 920, 540
    with Image.new("RGBA", (W, H), _BG) as img:
        draw = ImageDraw.Draw(img)

        f_title = _font(18)
        f_hdr   = _font(12)
        f_sm    = _font(11)

        sev_col = _RED if drift.severity == "ALERT" else (_AMBER if drift.severity == "WATCH" else _MINT)
        scope_txt = _ascii(title or drift.scope_label, max_len=38, fallback="Team")

        # Header
        _card(draw, (18, 14, W - 18, 76), radius=12)
        draw.rectangle((18, 22, 24, 68), fill=sev_col)
        draw.text((36, 20), f"VELOCITY DRIFT & SCOPE CREEP [{drift.severity}]  |  {scope_txt}", fill=_TEXT, font=f_title)
        sub = (
            f"Holt-Winters Next: {drift.holt_winters_forecast:.1f}/wk (trend {drift.holt_winters_trend:+.2f})  |  "
            f"Scope Ratio: {drift.scope_creep_ratio:.2f}x  |  "
            f"JS Div: {drift.js_divergence:.3f}  |  KL Div: {drift.kl_divergence:.3f}"
        )
        draw.text((36, 48), sub, fill=_SUBTEXT, font=f_sm)

        # Top Panel: Throughput + EWMA + Kalman + UCL/LCL
        top_box = (18, 86, W - 18, 316)
        bot_box = (18, 326, W - 18, H - 52)
        _card(draw, top_box, radius=10)
        _card(draw, bot_box, radius=10)

        draw.text((32, 94), "WEEKLY THROUGHPUT vs EWMA & KALMAN VELOCITY TRACKER", fill=_SUBTEXT, font=f_hdr)
        draw.text((32, 334), "PAGE'S CUSUM CONTROL CHART (S- DROP / S+ SURGE vs THRESHOLD h)", fill=_SUBTEXT, font=f_hdr)

        n = len(drift.raw_throughput)
        pl, pr = 64, W - 36
        pw = pr - pl

        if n >= 1:
            # Top Plot Bounds
            t_top, t_bot = 118, 286
            t_h = t_bot - t_top
            max_v = max(
                1.0,
                max(drift.raw_throughput, default=0.0),
                max(drift.ewma_ucl, default=0.0),
                max(drift.kalman_velocity, default=0.0),
            ) * 1.15

            for step in range(4):
                val = max_v * (step / 3.0)
                yp = int(t_bot - (val / max_v) * t_h)
                draw.line([(pl, yp), (pr, yp)], fill=_GRID, width=1)
                draw.text((26, yp - 6), f"{val:4.1f}", fill=_SUBTEXT, font=f_sm)

            x_coords = [
                int(pl + (i / float(max(1, n - 1))) * pw) if n > 1 else (pl + pr) // 2
                for i in range(n)
            ]

            # Raw throughput bars
            bw = max(6, min(26, int((pw / max(1, n)) * 0.45)))
            for i, val in enumerate(drift.raw_throughput):
                x = x_coords[i]
                bh = int((val / max_v) * t_h)
                draw.rounded_rectangle((x - bw // 2, t_bot - bh, x + bw // 2, t_bot), radius=3, fill=(65, 72, 92))

            # UCL / LCL dashed bounds
            for series_bounds, col in ((drift.ewma_ucl, _RED), (drift.ewma_lcl, _AMBER)):
                pts = [(x_coords[i], int(t_bot - (min(max_v, v) / max_v) * t_h)) for i, v in enumerate(series_bounds)]
                for i in range(len(pts) - 1):
                    if i % 2 == 0 or len(pts) <= 6:
                        draw.line([pts[i], pts[i + 1]], fill=col, width=1)

            # EWMA & Kalman lines
            ewma_pts = [(x_coords[i], int(t_bot - (min(max_v, v) / max_v) * t_h)) for i, v in enumerate(drift.ewma_values)]
            kf_pts = [(x_coords[i], int(t_bot - (min(max_v, v) / max_v) * t_h)) for i, v in enumerate(drift.kalman_velocity)]
            for i in range(len(ewma_pts) - 1):
                draw.line([ewma_pts[i], ewma_pts[i + 1]], fill=_BLURPLE, width=3)
            for i in range(len(kf_pts) - 1):
                draw.line([kf_pts[i], kf_pts[i + 1]], fill=_MINT, width=2)
            for x, y in kf_pts:
                draw.ellipse((x - 3, y - 3, x + 3, y + 3), fill=_MINT)

            # Bottom Plot: CUSUM
            b_top, b_bot = 356, H - 78
            b_h = b_bot - b_top
            max_c = max(
                1.0,
                drift.cusum_threshold_h * 1.25,
                max(drift.cusum_pos, default=0.0),
                max(drift.cusum_neg, default=0.0),
            )
            for step in range(3):
                val = max_c * (step / 2.0)
                yp = int(b_bot - (val / max_c) * b_h)
                draw.line([(pl, yp), (pr, yp)], fill=_GRID, width=1)
                draw.text((26, yp - 6), f"{val:4.1f}", fill=_SUBTEXT, font=f_sm)

            # Threshold h line
            if drift.cusum_threshold_h > 0:
                hy = int(b_bot - (min(max_c, drift.cusum_threshold_h) / max_c) * b_h)
                _dashed_hline(draw, pl, pr, hy, _RED, width=2)
                draw.text((pr - 66, hy - 14), f"h={drift.cusum_threshold_h:.1f}", fill=_RED, font=f_sm)

            neg_pts = [(x_coords[i], int(b_bot - (min(max_c, v) / max_c) * b_h)) for i, v in enumerate(drift.cusum_neg)]
            pos_pts = [(x_coords[i], int(b_bot - (min(max_c, v) / max_c) * b_h)) for i, v in enumerate(drift.cusum_pos)]
            for i in range(len(neg_pts) - 1):
                draw.line([neg_pts[i], neg_pts[i + 1]], fill=_RED, width=3)
            for i in range(len(pos_pts) - 1):
                draw.line([pos_pts[i], pos_pts[i + 1]], fill=_CYAN, width=2)

            for idx in drift.cusum_drop_indices:
                if idx < len(neg_pts):
                    x, y = neg_pts[idx]
                    draw.ellipse((x - 5, y - 5, x + 5, y + 5), fill=_RED, outline=_TEXT, width=1)

            # Week labels on bottom X axis
            for i, lbl in enumerate(drift.week_labels):
                if n <= 8 or i % 2 == 0 or i == n - 1:
                    x = x_coords[i]
                    lb = draw.textbbox((0, 0), lbl, font=f_sm)
                    draw.text((x - (lb[2] - lb[0]) // 2, b_bot + 6), lbl, fill=_SUBTEXT, font=f_sm)

        # Legend Footer
        ly = H - 36
        items = [
            (_BLURPLE, "EWMA"),
            (_MINT, "Kalman Velocity (F121)"),
            (_AMBER, "EWMA LCL"),
            (_RED, "CUSUM S- Drop (F105)"),
            (_CYAN, "CUSUM S+ Surge"),
        ]
        lx = 24
        for col, txt in items:
            draw.line([(lx, ly + 6), (lx + 16, ly + 6)], fill=col, width=3)
            draw.text((lx + 22, ly), txt, fill=_SUBTEXT, font=f_sm)
            lx += 168

        draw.text(
            (22, H - 18),
            "EWMA + Holt-Winters (F104) + Kalman (F121) + CUSUM (F105) + KL/JS Divergence (F124)",
            fill=_MUTED,
            font=f_sm,
        )

        buf = io.BytesIO()
        img.save(buf, format="PNG")
        buf.seek(0)
        return buf


# ─────────────────────────────────────────────────────────────────────────────
# 3. Cross-Project Workload Contention 7-14 Day Bar Chart (920 x 500)
# ─────────────────────────────────────────────────────────────────────────────

def render_contention_chart(
    report: WorkloadContentionReport,
    username: str = "User",
) -> io.BytesIO:
    """Renders stacked daily Calibrated Load + Poisson Interrupt Buffer vs Capacity."""
    W, H = 920, 500
    with Image.new("RGBA", (W, H), _BG) as img:
        draw = ImageDraw.Draw(img)

        f_title = _font(18)
        f_sm    = _font(11)

        clean_user = _ascii(username, max_len=24, fallback="Member")
        bn_cnt = len(report.bottleneck_days)
        bar_col = _RED if bn_cnt > 0 else _MINT

        # Header
        _card(draw, (18, 14, W - 18, 76), radius=12)
        draw.rectangle((18, 22, 24, 68), fill=bar_col)
        draw.text((36, 20), f"CROSS-PROJECT WORKLOAD CONTENTION ({report.horizon_days}D)  |  {clean_user}", fill=_TEXT, font=f_title)
        sub = (
            f"Daily Cap: {report.daily_capacity_hours:.1f}h ({report.weekly_capacity_hours:.0f}h/wk)  |  "
            f"Bayesian Bias: {report.bias.multiplier:.2f}x (n={report.bias.sample_count})  |  "
            f"Poisson Buffer: +{report.interrupt_buffer.buffer_hours_per_day:.1f}h/d  |  "
            f"Bottlenecks: {bn_cnt}d"
        )
        draw.text((36, 48), sub, fill=_SUBTEXT, font=f_sm)

        # Chart Card
        _card(draw, (18, 88, W - 18, H - 56), radius=12)
        pl, pr, pt, pb = 66, W - 36, 118, H - 96
        pw, ph = pr - pl, pb - pt

        slots = report.slots[:14]
        n = len(slots)
        if n > 0:
            max_h = max(
                report.daily_capacity_hours * 1.25,
                max((s.total_load_hours for s in slots), default=0.0) * 1.15,
                2.0,
            )

            # Horizontal grid
            for step in range(5):
                val = max_h * (step / 4.0)
                yp = int(pb - (val / max_h) * ph)
                draw.line([(pl, yp), (pr, yp)], fill=_GRID, width=1)
                draw.text((26, yp - 6), f"{val:4.1f}h", fill=_SUBTEXT, font=f_sm)

            # Weekday capacity reference line
            cap_y = int(pb - (min(max_h, report.daily_capacity_hours) / max_h) * ph)
            _dashed_hline(draw, pl, pr, cap_y, _MINT, width=2)
            draw.text((pr - 88, cap_y - 14), f"Cap {report.daily_capacity_hours:.1f}h/d", fill=_MINT, font=f_sm)

            slot_w = pw / float(n)
            bw = max(14, int(slot_w * 0.60))
            for i, s in enumerate(slots):
                cx = int(pl + slot_w * i + slot_w / 2.0)
                bx1 = cx - bw // 2
                bx2 = cx + bw // 2

                cal_h = int((min(max_h, s.committed_cal_hours) / max_h) * ph)
                tot_h = int((min(max_h, s.total_load_hours) / max_h) * ph)

                # Bottom segment: Committed calibrated workload
                base_col = _RED if s.is_bottleneck else (_AMBER if s.is_tight else _BLURPLE)
                if cal_h > 0:
                    draw.rounded_rectangle((bx1, pb - cal_h, bx2, pb), radius=3, fill=base_col)

                # Top stacked segment: Poisson interrupt buffer
                if tot_h > cal_h:
                    draw.rounded_rectangle((bx1, pb - tot_h, bx2, pb - cal_h), radius=2, fill=_PURPLE)

                # Utilization label above bar
                utxt = f"{s.utilization_pct:.0f}%"
                ub = draw.textbbox((0, 0), utxt, font=f_sm)
                draw.text((cx - (ub[2] - ub[0]) // 2, pb - tot_h - 15), utxt, fill=_RED if s.is_bottleneck else _TEXT, font=f_sm)

                # Day label
                short_lbl = s.day.strftime("%a\n%d/%m") if n <= 10 else s.day.strftime("%d/%m")
                lb = draw.textbbox((0, 0), short_lbl.split("\n")[0], font=f_sm)
                draw.text((cx - (lb[2] - lb[0]) // 2, pb + 6), short_lbl.split("\n")[0], fill=_SUBTEXT, font=f_sm)

        # Legend Footer
        ly = H - 40
        legend = [
            (_BLURPLE, "Committed (Safe)"),
            (_AMBER, "Tight (80-100%)"),
            (_RED, "Bottleneck (>100%)"),
            (_PURPLE, "Poisson Interrupt Buffer"),
        ]
        lx = 24
        for col, txt in legend:
            draw.rectangle((lx, ly + 2, lx + 12, ly + 12), fill=col)
            draw.text((lx + 18, ly), txt, fill=_SUBTEXT, font=f_sm)
            lx += 205

        draw.text(
            (22, H - 18),
            f"Bayesian Bias Calibrator (F103) + Poisson Interrupt Buffer (F126)  |  Projects: {report.projects_scanned} (Federated: {report.federated_projects_used})",
            fill=_MUTED,
            font=f_sm,
        )

        buf = io.BytesIO()
        img.save(buf, format="PNG")
        buf.seek(0)
        return buf
