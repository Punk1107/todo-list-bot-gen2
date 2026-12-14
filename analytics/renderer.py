"""
analytics/renderer.py — Pure Python Pillow High-DPI Analytics Renderers (Gen 6.0)

Zero external chart APIs (replaces QuickChart 100%).
All renderers operate purely in-memory via io.BytesIO PNG buffers and are designed
to run inside asyncio.to_thread() in < 80ms:

  1. render_weekly_snapshot_card  — 4-panel Weekly Productivity Snapshot (960x560)
  2. render_peak_hours_polar_chart — 24-Hour Polar Rose + Cosinor Harmonic Curve (880x560)
  3. render_flow_control_chart     — Lead/Cycle Time Scatter + P² P50/P85/P95 + MAD Outliers (920x540)
"""
from __future__ import annotations

import io
import math
import re
from datetime import datetime
from typing import Sequence

from PIL import Image, ImageDraw, ImageFont

from analytics.models import FlowControlAnalysis, PeakHoursAnalysis, WeeklyMetrics, WrappedReport

# Discord Dark Palette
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


def _font(size: int = 14) -> ImageFont.ImageFont | ImageFont.FreeTypeFont:
    """Return a cached scalable default font (Pillow >= 10.1 FreeType default)."""
    cached = _FONT_CACHE.get(size)
    if cached is not None:
        return cached
    try:
        f = ImageFont.load_default(size=size)
    except TypeError:  # pragma: no cover — Pillow 10.0 fallback
        f = ImageFont.load_default()
    _FONT_CACHE[size] = f
    return f


def _safe_ascii(text: str, max_len: int = 32, fallback: str = "User") -> str:
    """Sanitize strings for built-in Latin Pillow font (prevents missing-glyph boxes)."""
    cleaned = _NON_ASCII_RE.sub("", str(text or "")).strip()
    if not cleaned:
        cleaned = fallback
    if len(cleaned) > max_len:
        return cleaned[: max(1, max_len - 2)].rstrip() + ".."
    return cleaned


def _rounded_rect(
    draw: ImageDraw.ImageDraw,
    box: tuple[int, int, int, int],
    *,
    radius: int = 12,
    fill: tuple[int, int, int] | tuple[int, int, int, int] = _CARD,
    outline: tuple[int, int, int] | None = _BORDER,
    width: int = 1,
) -> None:
    draw.rounded_rectangle(box, radius=radius, fill=fill, outline=outline, width=width)


def _dashed_hline(
    draw: ImageDraw.ImageDraw,
    x0: int,
    x1: int,
    y: int,
    color: tuple[int, int, int],
    dash: int = 8,
    gap: int = 5,
    width: int = 2,
) -> None:
    x = x0
    while x < x1:
        x_end = min(x + dash, x1)
        draw.line([(x, y), (x_end, y)], fill=color, width=width)
        x += dash + gap


def _score_color(score: int) -> tuple[int, int, int]:
    if score >= 80:
        return _MINT
    if score >= 60:
        return _BLURPLE
    if score >= 40:
        return _AMBER
    return _RED


def _score_tier(score: int) -> str:
    if score >= 80:
        return "EXCELLENT"
    if score >= 60:
        return "STRONG"
    if score >= 40:
        return "STEADY"
    return "BUILDING"


def _draw_ring_gauge(
    base_img: Image.Image,
    center: tuple[int, int],
    radius: int,
    thickness: int,
    pct: float,
    fg_color: tuple[int, int, int],
    bg_color: tuple[int, int, int] = (55, 58, 65),
) -> None:
    """Render a crisp 2x-supersampled anti-aliased donut ring gauge onto base_img."""
    scale = 2
    pad = 8
    size = (radius + pad) * 2
    hi_size = size * scale
    with Image.new("RGBA", (hi_size, hi_size), (0, 0, 0, 0)) as ring_img:
        rd = ImageDraw.Draw(ring_img)

        r_hi = radius * scale
        t_hi = thickness * scale
        cx_hi = hi_size // 2
        cy_hi = hi_size // 2
        bbox = (cx_hi - r_hi, cy_hi - r_hi, cx_hi + r_hi, cy_hi + r_hi)

        # Full background track
        rd.arc(bbox, start=0, end=360, fill=bg_color + (255,), width=t_hi)

        # Active progress arc starting at 12 o'clock (-90 deg)
        clamped = max(0.0, min(100.0, float(pct)))
        if clamped > 0.0:
            sweep = 360.0 * (clamped / 100.0)
            rd.arc(bbox, start=-90.0, end=-90.0 + sweep, fill=fg_color + (255,), width=t_hi)

        resample = getattr(Image, "Resampling", Image).LANCZOS
        with ring_img.resize((size, size), resample=resample) as ring_smooth:
            base_img.alpha_composite(ring_smooth, (center[0] - size // 2, center[1] - size // 2))


def _format_hours_short(hours: float) -> str:
    if hours < 1.0:
        return f"{int(round(hours * 60))}m"
    if hours < 24.0:
        return f"{hours:.1f}h"
    return f"{hours / 24.0:.1f}d"


# ─────────────────────────────────────────────────────────────────────────────
# 1. Pure Local Weekly Productivity Snapshot Card (4-Panel PNG, 960 x 560)
# ─────────────────────────────────────────────────────────────────────────────

def render_weekly_snapshot_card(
    metrics: WeeklyMetrics,
    username: str = "User",
) -> io.BytesIO:
    """
    Renders a 4-panel Weekly Productivity Snapshot card into an in-memory PNG:
      - Panel 1 (Top-Left):     Productivity Score Ring (0-100) + On-Time / Completion %
      - Panel 2 (Top-Right):    7-Day Completion Bar Chart + Avg Line
      - Panel 3 (Bottom-Left):  Priority Breakdown Horizontal Bars
      - Panel 4 (Bottom-Right): Streak, Focus Sessions, Time Logs & Top Categories
    """
    W, H = 960, 560
    with Image.new("RGBA", (W, H), _BG) as img:
        draw = ImageDraw.Draw(img)

        f_title = _font(20)
        f_hdr   = _font(14)
        f_med   = _font(13)
        f_sm    = _font(11)
        f_big   = _font(32)
        f_stat  = _font(20)

        clean_user = _safe_ascii(username, max_len=24, fallback="Member")

        # ── Header Banner ─────────────────────────────────────────────────────────
        _rounded_rect(draw, (18, 14, W - 18, 76), radius=12, fill=_CARD, outline=_BORDER)
        draw.rectangle((18, 22, 24, 68), fill=_BLURPLE)
        draw.text((36, 22), f"WEEKLY PRODUCTIVITY SNAPSHOT  |  {clean_user}", fill=_TEXT, font=f_title)
        hdr_sub = (
            f"Window: {metrics.start_date} to {metrics.end_date} ({_safe_ascii(metrics.timezone, 20, 'UTC')})   "
            f"Tasks: {metrics.completed_count}/{metrics.total_tasks} done   "
            f"Focus: {metrics.focus_minutes_7d}m   Logged: {metrics.time_logged_hours_7d:.1f}h"
        )
        draw.text((36, 49), hdr_sub, fill=_SUBTEXT, font=f_sm)

        # ── 2x2 Panel Coordinates ─────────────────────────────────────────────────
        gap = 14
        top_y = 90
        mid_y = 316
        bot_y = H - 30
        left_x1 = 18
        left_x2 = W // 2 - gap // 2
        right_x1 = W // 2 + gap // 2
        right_x2 = W - 18

        p1 = (left_x1, top_y, left_x2, mid_y - gap // 2)       # Score Ring
        p2 = (right_x1, top_y, right_x2, mid_y - gap // 2)     # 7-Day Bar Chart
        p3 = (left_x1, mid_y + gap // 2, left_x2, bot_y)       # Priority Breakdown
        p4 = (right_x1, mid_y + gap // 2, right_x2, bot_y)     # Streak & Focus Status

        for box in (p1, p2, p3, p4):
            _rounded_rect(draw, box, radius=12, fill=_CARD, outline=_BORDER)

        # ── Panel 1: Productivity Score Ring ──────────────────────────────────────
        draw.text((p1[0] + 16, p1[1] + 12), "PRODUCTIVITY SCORE", fill=_SUBTEXT, font=f_hdr)
        sc_color = _score_color(metrics.productivity_score)
        ring_cx = p1[0] + 106
        ring_cy = p1[1] + 122
        _draw_ring_gauge(img, (ring_cx, ring_cy), radius=64, thickness=14, pct=metrics.productivity_score, fg_color=sc_color)

        score_str = str(metrics.productivity_score)
        sb = draw.textbbox((0, 0), score_str, font=f_big)
        draw.text((ring_cx - (sb[2] - sb[0]) // 2, ring_cy - 22), score_str, fill=_TEXT, font=f_big)
        tier_str = _score_tier(metrics.productivity_score)
        tb = draw.textbbox((0, 0), tier_str, font=f_sm)
        draw.text((ring_cx - (tb[2] - tb[0]) // 2, ring_cy + 16), tier_str, fill=sc_color, font=f_sm)

        # Right stats inside Panel 1
        sx = p1[0] + 206
        sy = p1[1] + 48
        kpis = [
            ("Completed", f"{metrics.completed_count} / {metrics.total_tasks}", _MINT),
            ("On-Time Rate", f"{metrics.on_time_rate_percent:.1f}%", _CYAN),
            ("Completion Rate", f"{metrics.completion_rate_percent:.1f}%", _BLURPLE),
            ("Pending / Overdue", f"{metrics.pending_count} / {metrics.completed_overdue_count}", _AMBER),
        ]
        for idx, (label, val, col) in enumerate(kpis):
            ry = sy + idx * 39
            draw.ellipse((sx, ry + 5, sx + 8, ry + 13), fill=col)
            draw.text((sx + 16, ry), label, fill=_SUBTEXT, font=f_sm)
            draw.text((sx + 16, ry + 14), val, fill=_TEXT, font=f_hdr)

        # ── Panel 2: 7-Day Completions Bar Chart ──────────────────────────────────
        draw.text((p2[0] + 16, p2[1] + 12), "7-DAY COMPLETIONS", fill=_SUBTEXT, font=f_hdr)
        daily = list(metrics.daily_completions[:7])
        while len(daily) < 7:
            daily.append(0)
        labels = list(metrics.daily_labels[:7]) if len(metrics.daily_labels) >= 7 else ["D1", "D2", "D3", "D4", "D5", "D6", "D7"]
        avg_val = sum(daily) / 7.0
        draw.text((p2[2] - 122, p2[1] + 14), f"Avg: {avg_val:.1f}/day", fill=_CYAN, font=f_sm)

        chart_l = p2[0] + 28
        chart_r = p2[2] - 20
        chart_t = p2[1] + 46
        chart_b = p2[3] - 32
        chart_w = chart_r - chart_l
        chart_h = chart_b - chart_t
        max_d = max(1, max(daily))
        peak_idx = daily.index(max(daily)) if max(daily) > 0 else -1

        # Grid lines
        for step in range(4):
            gy = int(chart_b - (step / 3.0) * chart_h)
            draw.line([(chart_l, gy), (chart_r, gy)], fill=_GRID, width=1)

        # Average reference line
        if avg_val > 0:
            avg_y = int(chart_b - (avg_val / max_d) * chart_h)
            _dashed_hline(draw, chart_l, chart_r, avg_y, _CYAN, dash=6, gap=4, width=1)

        slot_w = chart_w / 7.0
        bar_w = int(min(36, slot_w * 0.56))
        for i, val in enumerate(daily):
            cx = int(chart_l + slot_w * i + slot_w / 2.0)
            bx1 = cx - bar_w // 2
            bx2 = cx + bar_w // 2
            bh = int((val / max_d) * chart_h) if val > 0 else 3
            by1 = chart_b - bh
            b_col = _MINT if i == peak_idx else (_BLURPLE if val > 0 else _GRID)
            draw.rounded_rectangle((bx1, by1, bx2, chart_b), radius=4, fill=b_col)
            val_txt = str(val)
            vb = draw.textbbox((0, 0), val_txt, font=f_sm)
            draw.text((cx - (vb[2] - vb[0]) // 2, by1 - 15), val_txt, fill=_TEXT if val > 0 else _MUTED, font=f_sm)
            lb = draw.textbbox((0, 0), labels[i], font=f_sm)
            draw.text((cx - (lb[2] - lb[0]) // 2, chart_b + 7), labels[i], fill=_SUBTEXT, font=f_sm)

        # ── Panel 3: Priority Breakdown ───────────────────────────────────────────
        draw.text((p3[0] + 16, p3[1] + 12), "PRIORITY BREAKDOWN", fill=_SUBTEXT, font=f_hdr)
        pb = metrics.priority_breakdown or {}
        tiers = [
            ("Critical (P6-P7)", sum(pb.get(k, 0) for k in (6, 7)), _RED),
            ("High     (P4-P5)", sum(pb.get(k, 0) for k in (4, 5)), _ORANGE),
            ("Medium   (P2-P3)", sum(pb.get(k, 0) for k in (2, 3)), _AMBER),
            ("Low      (P0-P1)", sum(pb.get(k, 0) for k in (0, 1)), _BLURPLE),
        ]
        tier_total = max(1, sum(c for _, c, _ in tiers))
        bar_left = p3[0] + 138
        bar_right = p3[2] - 64
        bar_max_w = max(40, bar_right - bar_left)

        for idx, (label, cnt, col) in enumerate(tiers):
            ry = p3[1] + 48 + idx * 38
            draw.text((p3[0] + 18, ry + 2), label, fill=_TEXT, font=f_sm)
            draw.rounded_rectangle((bar_left, ry + 2, bar_right, ry + 18), radius=5, fill=_CARD_INNER)
            if cnt > 0:
                fw = max(8, int((cnt / tier_total) * bar_max_w))
                draw.rounded_rectangle((bar_left, ry + 2, bar_left + fw, ry + 18), radius=5, fill=col)
            pct = (cnt / tier_total) * 100.0 if sum(c for _, c, _ in tiers) > 0 else 0.0
            draw.text((bar_right + 8, ry + 2), f"{cnt} ({pct:.0f}%)", fill=_SUBTEXT, font=f_sm)

        # ── Panel 4: Streak & Focus Status ────────────────────────────────────────
        draw.text((p4[0] + 16, p4[1] + 12), "STREAK & FOCUS TELEMETRY", fill=_SUBTEXT, font=f_hdr)

        stat_boxes = [
            ("Current Streak", f"{metrics.streak_days}d", _AMBER),
            ("Longest Streak", f"{metrics.longest_streak}d", _MINT),
            ("Pomodoro Focus", f"{metrics.focus_minutes_7d}m", _CYAN),
            ("Time Logged", f"{metrics.time_logged_hours_7d:.1f}h", _PURPLE),
        ]
        bw = (p4[2] - p4[0] - 44) // 2
        bh = 56
        for idx, (lbl, val, col) in enumerate(stat_boxes):
            col_i = idx % 2
            row_i = idx // 2
            bx = p4[0] + 16 + col_i * (bw + 12)
            by = p4[1] + 42 + row_i * (bh + 10)
            _rounded_rect(draw, (bx, by, bx + bw, by + bh), radius=8, fill=_CARD_INNER, outline=_BORDER)
            draw.rectangle((bx, by + 10, bx + 4, by + bh - 10), fill=col)
            draw.text((bx + 12, by + 8), lbl, fill=_SUBTEXT, font=f_sm)
            draw.text((bx + 12, by + 24), val, fill=_TEXT, font=f_stat)

        # Top categories strip at bottom of Panel 4
        cat_y = p4[1] + 174
        top_cats = metrics.top_categories[:3]
        if top_cats:
            cat_str = "Top: " + "  |  ".join(
                f"{_safe_ascii(c.get('name', 'General'), 14, 'Cat')} ({c.get('count', 0)})"
                for c in top_cats
            )
        else:
            cat_str = "Top Categories: No categorized tasks this week"
        draw.text((p4[0] + 18, cat_y), cat_str[:62], fill=_SUBTEXT, font=f_sm)

        # Footer
        draw.text(
            (22, H - 22),
            "Pure In-Bot Local Analytics (PostgreSQL + Pillow)  |  Zero External APIs",
            fill=_MUTED,
            font=f_sm,
        )

        buf = io.BytesIO()
        img.save(buf, format="PNG")
        buf.seek(0)
        return buf


# ─────────────────────────────────────────────────────────────────────────────
# 2. 24-Hour Peak Productivity Polar Rose + Cosinor Chart (880 x 560)
# ─────────────────────────────────────────────────────────────────────────────

def render_peak_hours_polar_chart(
    analysis: PeakHoursAnalysis,
    username: str = "User",
) -> io.BytesIO:
    """
    Renders a 24-Hour Polar Rose Chart overlaid with the 2-Harmonic Cosinor
    Regression Curve and a right-hand Golden Focus Windows telemetry panel.
    """
    W, H = 880, 560
    with Image.new("RGBA", (W, H), _BG) as img:
        draw = ImageDraw.Draw(img)

        f_title = _font(19)
        f_hdr   = _font(14)
        f_med   = _font(13)
        f_sm    = _font(11)
        f_stat  = _font(18)

        clean_user = _safe_ascii(username, max_len=22, fallback="Member")

        # Header
        _rounded_rect(draw, (18, 14, W - 18, 72), radius=12, fill=_CARD, outline=_BORDER)
        draw.rectangle((18, 22, 24, 64), fill=_AMBER)
        draw.text((36, 20), f"PERSONAL ENERGY & PEAK CLOCK (24H)  |  {clean_user}", fill=_TEXT, font=f_title)
        draw.text(
            (36, 46),
            f"Window: Last {analysis.window_days}d  |  Timezone: {_safe_ascii(analysis.timezone, 22, 'UTC')}  |  "
            f"Tasks: {analysis.total_task_events}  |  Focus Cycles: {analysis.total_focus_events}",
            fill=_SUBTEXT,
            font=f_sm,
        )

        # Left Polar Panel & Right Info Panel
        left_box = (18, 86, 534, H - 30)
        right_box = (548, 86, W - 18, H - 30)
        _rounded_rect(draw, left_box, radius=12, fill=_CARD, outline=_BORDER)
        _rounded_rect(draw, right_box, radius=12, fill=_CARD, outline=_BORDER)

        cx = (left_box[0] + left_box[2]) // 2
        cy = (left_box[1] + left_box[3]) // 2 + 8
        max_r = 178

        # Concentric guide rings
        for frac in (0.25, 0.50, 0.75, 1.0):
            r = int(max_r * frac)
            draw.ellipse((cx - r, cy - r, cx + r, cy + r), outline=_GRID, width=1)

        # Radial spokes every 3 hours + clock labels (00 at top, clockwise)
        for h in range(0, 24, 3):
            angle = (h / 24.0) * 2.0 * math.pi - math.pi / 2.0
            x_end = cx + int(math.cos(angle) * max_r)
            y_end = cy + int(math.sin(angle) * max_r)
            draw.line([(cx, cy), (x_end, y_end)], fill=_GRID, width=1)

            lx = cx + int(math.cos(angle) * (max_r + 18))
            ly = cy + int(math.sin(angle) * (max_r + 18))
            lbl = f"{h:02d}h"
            lb = draw.textbbox((0, 0), lbl, font=f_sm)
            draw.text((lx - (lb[2] - lb[0]) // 2, ly - (lb[3] - lb[1]) // 2), lbl, fill=_SUBTEXT, font=f_sm)

        # Identify golden window hours for golden tinting
        golden_hours: set[int] = set()
        for gw in analysis.cosinor.golden_windows:
            cur = gw.start_hour
            for _ in range(24):
                golden_hours.add(cur)
                cur = (cur + 1) % 24
                if cur == gw.end_hour:
                    break

        scores = analysis.weighted_hourly_scores
        fitted = analysis.cosinor.fitted_curve
        max_scale = max(1.0, max(scores, default=0.0), max(fitted, default=0.0))

        # Draw 24 polar rose wedges on transparent overlay for smooth alpha blending
        with Image.new("RGBA", (W, H), (0, 0, 0, 0)) as overlay:
            od = ImageDraw.Draw(overlay)
            wedge_span = (2.0 * math.pi / 24.0) * 0.84

            for h in range(24):
                val = scores[h]
                if val <= 0.0:
                    continue
                r = max(10.0, (val / max_scale) * max_r)
                center_angle = (h / 24.0) * 2.0 * math.pi - math.pi / 2.0
                a0 = center_angle - wedge_span / 2.0
                a1 = center_angle + wedge_span / 2.0
                pts = [(cx, cy)]
                steps = 8
                for s in range(steps + 1):
                    ang = a0 + (a1 - a0) * (s / steps)
                    pts.append((cx + math.cos(ang) * r, cy + math.sin(ang) * r))
                fill_col = _AMBER + (180,) if h in golden_hours else _BLURPLE + (165,)
                out_col = _AMBER + (240,) if h in golden_hours else _CYAN + (210,)
                od.polygon(pts, fill=fill_col, outline=out_col)

            img.alpha_composite(overlay)
        draw = ImageDraw.Draw(img)

        # Overlay smooth 2-Harmonic Cosinor Curve (72 interpolated steps for silky curve)
        if analysis.total_events > 0 and max(fitted, default=0.0) > 0.0:
            curve_pts: list[tuple[float, float]] = []
            c = analysis.cosinor
            omega = 2.0 * math.pi / 24.0
            for step in range(73):
                h_f = (step / 72.0) * 24.0
                y_hat = max(
                    0.0,
                    c.mesor
                    + c.amplitude_1 * math.cos(omega * h_f - c.acrophase_1_rad)
                    + c.amplitude_2 * math.cos(2.0 * omega * h_f - c.acrophase_2_rad),
                )
                r = (min(max_scale, y_hat) / max_scale) * max_r
                ang = (h_f / 24.0) * 2.0 * math.pi - math.pi / 2.0
                curve_pts.append((cx + math.cos(ang) * r, cy + math.sin(ang) * r))

            for i in range(len(curve_pts) - 1):
                draw.line([curve_pts[i], curve_pts[i + 1]], fill=_MINT, width=3)

            # Peak hour marker dot
            pk_h = c.peak_hour
            pk_r = (min(max_scale, fitted[pk_h]) / max_scale) * max_r
            pk_ang = (pk_h / 24.0) * 2.0 * math.pi - math.pi / 2.0
            px = int(cx + math.cos(pk_ang) * pk_r)
            py = int(cy + math.sin(pk_ang) * pk_r)
            draw.ellipse((px - 6, py - 6, px + 6, py + 6), fill=_AMBER, outline=_TEXT, width=2)
        else:
            msg = "No completions/focus events in window yet"
            mb = draw.textbbox((0, 0), msg, font=f_med)
            draw.text((cx - (mb[2] - mb[0]) // 2, cy - 8), msg, fill=_SUBTEXT, font=f_med)

        # Center hub dot
        draw.ellipse((cx - 5, cy - 5, cx + 5, cy + 5), fill=_CARD, outline=_TEXT, width=2)

        # Legend inside left box bottom
        ly = left_box[3] - 24
        draw.rectangle((left_box[0] + 18, ly + 2, left_box[0] + 30, ly + 12), fill=_AMBER)
        draw.text((left_box[0] + 36, ly), "Golden Window", fill=_SUBTEXT, font=f_sm)
        draw.rectangle((left_box[0] + 144, ly + 2, left_box[0] + 156, ly + 12), fill=_BLURPLE)
        draw.text((left_box[0] + 162, ly), "Other Hours", fill=_SUBTEXT, font=f_sm)
        draw.line([(left_box[0] + 252, ly + 7), (left_box[0] + 272, ly + 7)], fill=_MINT, width=3)
        draw.text((left_box[0] + 278, ly), "Cosinor Fit", fill=_SUBTEXT, font=f_sm)

        # ── Right Side Telemetry Panel ────────────────────────────────────────────
        rx = right_box[0] + 16
        rw = right_box[2] - right_box[0] - 32
        draw.text((rx, right_box[1] + 14), "GOLDEN FOCUS WINDOWS", fill=_AMBER, font=f_hdr)

        if analysis.cosinor.golden_windows:
            for idx, gw in enumerate(analysis.cosinor.golden_windows[:2]):
                by = right_box[1] + 42 + idx * 66
                _rounded_rect(draw, (rx, by, rx + rw, by + 56), radius=8, fill=_CARD_INNER, outline=_BORDER)
                draw.rectangle((rx, by + 8, rx + 4, by + 48), fill=_AMBER if idx == 0 else _MINT)
                rank = "PRIMARY PEAK" if idx == 0 else "SECONDARY PEAK"
                draw.text((rx + 14, by + 8), f"{rank}  ({gw.share_percent:.0f}% energy)", fill=_SUBTEXT, font=f_sm)
                draw.text((rx + 14, by + 26), gw.label, fill=_TEXT, font=f_stat)
        else:
            _rounded_rect(draw, (rx, right_box[1] + 42, rx + rw, right_box[1] + 98), radius=8, fill=_CARD_INNER, outline=_BORDER)
            draw.text((rx + 14, right_box[1] + 62), "Complete tasks to unlock", fill=_SUBTEXT, font=f_med)

        # Circadian Metrics Box
        cm_y = right_box[1] + 184
        draw.text((rx, cm_y), "COSINOR HARMONIC MODEL", fill=_SUBTEXT, font=f_hdr)
        stats_list = [
            ("Peak Productivity Hour", f"{analysis.cosinor.peak_hour:02d}:00", _MINT),
            ("Low-Energy Trough", f"{analysis.cosinor.trough_hour:02d}:00", _CYAN),
            ("Rhythm Strength (R^2)", f"{analysis.cosinor.r_squared * 100:.1f}%", _BLURPLE),
            ("Shrinkage Confidence", f"{analysis.cosinor.shrinkage_weight * 100:.0f}%", _PURPLE),
            ("Total Weighted Events", f"{analysis.total_events}", _TEXT),
        ]
        for idx, (lbl, val, col) in enumerate(stats_list):
            ry = cm_y + 28 + idx * 42
            _rounded_rect(draw, (rx, ry, rx + rw, ry + 34), radius=6, fill=_CARD_INNER, outline=_BORDER)
            draw.text((rx + 12, ry + 10), lbl, fill=_SUBTEXT, font=f_sm)
            vb = draw.textbbox((0, 0), val, font=f_hdr)
            draw.text((rx + rw - (vb[2] - vb[0]) - 12, ry + 8), val, fill=col, font=f_hdr)

        # Footer
        draw.text(
            (22, H - 22),
            "Cosinor 2-Harmonic Regression (Feature 116)  |  Pure Python + Pillow",
            fill=_MUTED,
            font=f_sm,
        )

        buf = io.BytesIO()
        img.save(buf, format="PNG")
        buf.seek(0)
        return buf


# ─────────────────────────────────────────────────────────────────────────────
# 3. Cycle Time & Lead Time Control Chart (Scatter + P² + MAD, 920 x 540)
# ─────────────────────────────────────────────────────────────────────────────

def render_flow_control_chart(
    analysis: FlowControlAnalysis,
    username: str = "User",
) -> io.BytesIO:
    """
    Renders a Lead Time & Cycle Time Scatter Control Chart with:
      - Streaming P² Percentile Bands (P50 green, P85 amber, P95 red)
      - Lead Time dots (Blurple) and Cycle Time diamonds (Mint)
      - MAD Outlier markers (Red ring + #task_id label for M_i > 3.5)
    """
    W, H = 920, 540
    with Image.new("RGBA", (W, H), _BG) as img:
        draw = ImageDraw.Draw(img)

        f_title = _font(19)
        f_hdr   = _font(13)
        f_med   = _font(12)
        f_sm    = _font(11)

        clean_user = _safe_ascii(username, max_len=20, fallback="Member")
        scope = (
            f"Project: {_safe_ascii(analysis.project_name or f'#{analysis.project_id}', 22, 'Project')}"
            if analysis.project_id is not None
            else f"Personal ({clean_user})"
        )

        # Header
        _rounded_rect(draw, (18, 14, W - 18, 76), radius=12, fill=_CARD, outline=_BORDER)
        draw.rectangle((18, 22, 24, 68), fill=_CYAN)
        draw.text((36, 20), f"FLOW CONTROL CHART: LEAD & CYCLE TIME  |  {scope}", fill=_TEXT, font=f_title)
        ls = analysis.lead_stats
        cs = analysis.cycle_stats
        sub = (
            f"Window: {analysis.window_days}d  |  Tasks: {ls.sample_size} (Cycle measured: {cs.sample_size})  |  "
            f"Lead P50/P85/P95: {_format_hours_short(ls.p50)} / {_format_hours_short(ls.p85)} / {_format_hours_short(ls.p95)}  |  "
            f"Outliers (MAD): {ls.outlier_count}"
        )
        draw.text((36, 48), sub, fill=_SUBTEXT, font=f_sm)

        # Plot Card
        plot_card = (18, 88, W - 18, H - 72)
        _rounded_rect(draw, plot_card, radius=12, fill=_CARD, outline=_BORDER)

        pl = 84
        pr = W - 96
        pt = 114
        pb = H - 108
        pw = pr - pl
        ph = pb - pt

        samples = analysis.samples
        if not samples:
            msg = "No completed tasks in this time window to plot."
            mb = draw.textbbox((0, 0), msg, font=f_hdr)
            draw.text(((pl + pr) // 2 - (mb[2] - mb[0]) // 2, (pt + pb) // 2 - 8), msg, fill=_SUBTEXT, font=f_hdr)
        else:
            all_lead = [s.lead_time_hours for s in samples]
            all_cycle = [s.cycle_time_hours for s in samples if s.cycle_time_hours is not None]
            raw_max = max(all_lead + all_cycle + [ls.p95, cs.p95, 1.0])

            # Smart visual cap if extreme outlier dominates scale (> 3x P95)
            soft_cap = max(ls.p95 * 2.2, 4.0) if ls.p95 > 0 else raw_max
            y_max = min(raw_max * 1.12, soft_cap) if raw_max > soft_cap * 1.4 else raw_max * 1.12
            y_max = max(1.0, y_max)

            # Horizontal grid & Y labels
            for step in range(5):
                val = (y_max / 4.0) * step
                yp = int(pb - (val / y_max) * ph)
                draw.line([(pl, yp), (pr, yp)], fill=_GRID, width=1)
                ylbl = _format_hours_short(val)
                yb = draw.textbbox((0, 0), ylbl, font=f_sm)
                draw.text((pl - (yb[2] - yb[0]) - 10, yp - 6), ylbl, fill=_SUBTEXT, font=f_sm)

            # Streaming P² Percentile Reference Lines (Lead Time primary control bounds)
            ref_lines = [
                ("P50", ls.p50, _MINT),
                ("P85", ls.p85, _AMBER),
                ("P95", ls.p95, _RED),
            ]
            used_label_ys: list[int] = []
            for tag, val, col in ref_lines:
                if val <= 0:
                    continue
                yp = int(pb - (min(y_max, val) / y_max) * ph)
                _dashed_hline(draw, pl, pr, yp, col, dash=7, gap=5, width=2)
                # Avoid overlapping right-side labels
                lbl_y = yp - 6
                for prev_y in used_label_ys:
                    if abs(lbl_y - prev_y) < 14:
                        lbl_y = prev_y - 14
                used_label_ys.append(lbl_y)
                draw.text((pr + 8, lbl_y), f"{tag} {_format_hours_short(val)}", fill=col, font=f_sm)

            # X positioning across chronological sample indices
            n = len(samples)
            for idx, s in enumerate(samples):
                x = int(pl + (idx / float(max(1, n - 1))) * pw) if n > 1 else (pl + pr) // 2

                # Lead Time marker
                lead_capped = s.lead_time_hours > y_max
                ly = int(pb - (min(y_max, s.lead_time_hours) / y_max) * ph)
                if s.is_lead_outlier:
                    draw.ellipse((x - 8, ly - 8, x + 8, ly + 8), outline=_RED, width=2)
                    draw.ellipse((x - 4, ly - 4, x + 4, ly + 4), fill=_RED)
                    tag_txt = f"#{s.task_id}" + ("^" if lead_capped else "")
                    draw.text((min(pr - 36, x + 8), max(pt, ly - 10)), tag_txt, fill=_RED, font=f_sm)
                else:
                    draw.ellipse((x - 4, ly - 4, x + 4, ly + 4), fill=_BLURPLE, outline=_TEXT, width=1)

                # Cycle Time diamond marker (when measured)
                if s.cycle_time_hours is not None:
                    cy_p = int(pb - (min(y_max, s.cycle_time_hours) / y_max) * ph)
                    diamond = [(x, cy_p - 5), (x + 5, cy_p), (x, cy_p + 5), (x - 5, cy_p)]
                    fill_c = _ORANGE if s.is_cycle_outlier else _MINT
                    draw.polygon(diamond, fill=fill_c, outline=_TEXT)

            # X-axis date ticks (up to 6 evenly spaced dates)
            tick_count = min(6, n)
            if tick_count == 1:
                tick_indices = [0]
            else:
                tick_indices = sorted({int(round(i * (n - 1) / (tick_count - 1))) for i in range(tick_count)})
            for tidx in tick_indices:
                x = int(pl + (tidx / float(max(1, n - 1))) * pw) if n > 1 else (pl + pr) // 2
                draw.line([(x, pb), (x, pb + 5)], fill=_SUBTEXT, width=1)
                raw_iso = samples[tidx].completed_at_iso[:10]
                try:
                    dlbl = datetime.fromisoformat(raw_iso).strftime("%b %d")
                except Exception:
                    dlbl = raw_iso[5:]
                db_box = draw.textbbox((0, 0), dlbl, font=f_sm)
                draw.text((x - (db_box[2] - db_box[0]) // 2, pb + 8), dlbl, fill=_SUBTEXT, font=f_sm)

        # Bottom Summary & Legend Strip
        _rounded_rect(draw, (18, H - 62, W - 18, H - 24), radius=8, fill=_CARD, outline=_BORDER)
        leg_y = H - 50
        draw.ellipse((32, leg_y + 2, 42, leg_y + 12), fill=_BLURPLE, outline=_TEXT)
        draw.text((48, leg_y), f"Lead Time (Med {_format_hours_short(ls.median)}, MAD {_format_hours_short(ls.mad)})", fill=_TEXT, font=f_sm)

        dx = 310
        draw.polygon([(dx + 5, leg_y + 1), (dx + 10, leg_y + 6), (dx + 5, leg_y + 11), (dx, leg_y + 6)], fill=_MINT, outline=_TEXT)
        cyc_txt = (
            f"Cycle Time (Med {_format_hours_short(cs.median)}, P85 {_format_hours_short(cs.p85)})"
            if cs.sample_size > 0
            else "Cycle Time (no start signal yet)"
        )
        draw.text((dx + 16, leg_y), cyc_txt, fill=_TEXT, font=f_sm)

        ox = 635
        draw.ellipse((ox, leg_y + 1, ox + 12, leg_y + 13), outline=_RED, width=2)
        draw.ellipse((ox + 3, leg_y + 4, ox + 9, leg_y + 10), fill=_RED)
        draw.text((ox + 18, leg_y), f"MAD Outlier (M > 3.5): {ls.outlier_count} lead / {cs.outlier_count} cycle", fill=_SUBTEXT, font=f_sm)

        draw.text(
            (22, H - 18),
            "Streaming P^2 Quantiles (Feature 117) + Modified Z-Score / MAD (Feature 105)",
            fill=_MUTED,
            font=f_sm,
        )

        buf = io.BytesIO()
        img.save(buf, format="PNG")
        buf.seek(0)
        return buf


# ─────────────────────────────────────────────────────────────────────────────
# 4. Quarterly / Yearly "Productivity Wrapped" Poster (960x1200, Feature 35)
# ─────────────────────────────────────────────────────────────────────────────

def render_wrapped_poster(
    report: WrappedReport,
    username: str = "User",
    collaborator_name: str | None = None,
) -> io.BytesIO:
    """Render a high-resolution 960x1200 'Productivity Wrapped' vertical poster PNG."""
    W, H = 960, 1200
    with Image.new("RGB", (W, H), (18, 20, 28)) as img:
        draw = ImageDraw.Draw(img)

        # Top Neon Gradient Banner (horizontal blend Blurple -> Purple -> Cyan)
        banner_h = 220
        for y in range(banner_h):
            t_y = y / max(1, banner_h - 1)
            r = int(88 * (1 - t_y) + 42 * t_y)
            g = int(101 * (1 - t_y) + 45 * t_y)
            b = int(242 * (1 - t_y) + 96 * t_y)
            draw.line([(0, y), (W, y)], fill=(r, g, b))

        draw.text((44, 34), "TO-DO LIST BOT GEN 6.0", fill=_AMBER, font=_font(16))
        draw.text((44, 62), _safe_ascii(report.period_label, 28, "WRAPPED"), fill=_TEXT, font=_font(46))
        draw.text(
            (44, 126),
            f"{_safe_ascii(username, 28, 'User')}  |  {report.start_date} -> {report.end_date}",
            fill=(226, 232, 245),
            font=_font(20),
        )
        draw.text((44, 164), f"Timezone: {_safe_ascii(report.timezone, 28, 'UTC')}", fill=(195, 205, 225), font=_font(14))

        # Hero KPI Cards (2x2 Grid)
        cards = [
            ("TASKS COMPLETED", str(report.total_completed), "Shipped in period", _MINT),
            ("TOTAL FOCUS HOURS", f"{report.total_focus_hours:.1f}h", f"Habit check-ins: {report.habit_checkins}", _CYAN),
            ("LONGEST STREAK", f"{report.longest_streak} DAYS", f"Golden Hour: {report.golden_hour:02d}:00", _AMBER),
            ("TOP PRODUCTIVE MONTH", _safe_ascii(report.top_month_label, 12, "N/A"), f"{report.top_month_count} tasks closed", _PURPLE),
        ]
        cw, ch = 424, 152
        for idx, (lbl, big, sub, accent) in enumerate(cards):
            col = idx % 2
            row = idx // 2
            x0 = 44 + col * (cw + 24)
            y0 = 246 + row * (ch + 20)
            _rounded_rect(draw, (x0, y0, x0 + cw, y0 + ch), radius=16, fill=_CARD, outline=_BORDER, width=2)
            draw.rounded_rectangle((x0, y0, x0 + 8, y0 + ch), radius=4, fill=accent)
            draw.text((x0 + 26, y0 + 18), lbl, fill=_SUBTEXT, font=_font(14))
            draw.text((x0 + 26, y0 + 48), big, fill=_TEXT, font=_font(40))
            draw.text((x0 + 26, y0 + 108), sub, fill=accent, font=_font(15))

        # Monthly Momentum Bar Chart Card
        chart_box = (44, 608, W - 44, 878)
        _rounded_rect(draw, chart_box, radius=16, fill=_CARD, outline=_BORDER, width=2)
        draw.text((70, 626), "MONTHLY OUTPUT MOMENTUM", fill=_TEXT, font=_font(18))

        bars = list(report.monthly_counts) or [(report.top_month_label, report.total_completed)]
        max_v = max((v for _, v in bars), default=1) or 1
        bx0, bx1 = 76, W - 76
        by_top, by_bot = 674, 830
        slot_w = (bx1 - bx0) / max(1, len(bars))
        bar_w = max(16, min(68, int(slot_w * 0.62)))

        for idx, (mlbl, val) in enumerate(bars):
            cx = int(bx0 + (idx + 0.5) * slot_w)
            bh = int(((val / max_v) * (by_bot - by_top))) if val > 0 else 4
            bcol = _MINT if mlbl == report.top_month_label and val > 0 else _BLURPLE
            draw.rounded_rectangle(
                (cx - bar_w // 2, by_bot - bh, cx + bar_w // 2, by_bot),
                radius=6,
                fill=bcol,
            )
            draw.text((cx - 12, by_bot + 8), _safe_ascii(mlbl, 4, "M"), fill=_SUBTEXT, font=_font(13))
            if val > 0:
                draw.text((cx - 10, max(by_top - 18, by_bot - bh - 20)), str(val), fill=_TEXT, font=_font(13))

        # Bottom Highlights Strip (RPG Rank, Top Tag, Top Collaborator)
        y_bot_card = 902
        _rounded_rect(draw, (44, y_bot_card, W - 44, 1126), radius=16, fill=_CARD, outline=_BORDER, width=2)
        draw.text((70, y_bot_card + 20), "SIGNATURE HIGHLIGHTS", fill=_AMBER, font=_font(16))

        rpg_line = f"RPG Rank: Level {report.rpg_level} ({_safe_ascii(report.rpg_title, 28, 'Adventurer')})  |  {report.rpg_exp:,} EXP"
        tag_line = f"Most Used Tag: {_safe_ascii(report.most_used_tag, 26, 'None')}  |  Peak Productivity Hour: {report.golden_hour:02d}:00 - {(report.golden_hour + 1) % 24:02d}:00"
        collab_display = (
            _safe_ascii(collaborator_name, 24, f"User {report.top_collaborator_id}")
            if collaborator_name
            else (f"User #{report.top_collaborator_id}" if report.top_collaborator_id else "Solo Focus Legend")
        )
        collab_suffix = f" ({report.top_collaborator_count} shared kudos)" if report.top_collaborator_id else ""
        collab_line = f"Top Collaborator: {collab_display}{collab_suffix}"

        draw.text((70, y_bot_card + 62), rpg_line, fill=_TEXT, font=_font(20))
        draw.text((70, y_bot_card + 110), tag_line, fill=_CYAN, font=_font(19))
        draw.text((70, y_bot_card + 158), collab_line, fill=_MINT, font=_font(19))

        draw.text(
            (44, H - 46),
            "Pure In-Bot Local Analytics  |  PostgreSQL + Pillow  |  Zero External APIs",
            fill=_MUTED,
            font=_font(14),
        )

        buf = io.BytesIO()
        img.save(buf, format="PNG", optimize=True)
        buf.seek(0)
        return buf
