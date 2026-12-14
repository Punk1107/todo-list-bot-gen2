"""
goals_habits/renderer.py — Pure Python Pillow Monthly Habit Calendar Matrix PNG (Feature 34).

Renders a crisp Discord-dark heatmap matrix of every active habit × days 1..31:
  - Done          : Mint Green (#57F287)
  - Stacked Chain : Blurple (#5865F2) with Gold ring (#FEE75C)
  - Grace Skip    : Cyan-Slate (#4E8098)
  - Rest Day      : Soft Indigo-Slate (#3B4252)
  - Missed        : Soft Crimson (#ED4245)
  - Future/Open   : Subtle Dark (#2B2D31)
"""
from __future__ import annotations

import io
import re

from PIL import Image, ImageDraw, ImageFont

from goals_habits.models import HabitCalendarMatrix

_BG = (30, 31, 34)
_CARD = (43, 45, 49)
_BORDER = (58, 61, 68)
_TEXT = (242, 243, 245)
_SUBTEXT = (148, 155, 164)

_COLOR_DONE = (87, 242, 135)
_COLOR_STACKED = (88, 101, 242)
_COLOR_GOLD = (254, 231, 92)
_COLOR_SKIP = (78, 168, 222)
_COLOR_REST = (66, 72, 86)
_COLOR_MISSED = (224, 79, 95)
_COLOR_FUTURE = (37, 39, 44)

_NON_ASCII_RE = re.compile(r"[^\x20-\x7E]+")
_FONT_CACHE: dict[int, ImageFont.ImageFont | ImageFont.FreeTypeFont] = {}


def _font(size: int = 14) -> ImageFont.ImageFont | ImageFont.FreeTypeFont:
    cached = _FONT_CACHE.get(size)
    if cached is not None:
        return cached
    try:
        f = ImageFont.load_default(size=size)
    except TypeError:
        f = ImageFont.load_default()
    _FONT_CACHE[size] = f
    return f


def _safe_ascii(text: str, max_len: int = 22, fallback: str = "Habit") -> str:
    cleaned = _NON_ASCII_RE.sub("", str(text or "")).strip()
    if not cleaned:
        cleaned = fallback
    if len(cleaned) > max_len:
        return cleaned[: max(1, max_len - 2)].rstrip() + ".."
    return cleaned


def render_habit_calendar_png(
    matrix: HabitCalendarMatrix,
    username: str = "User",
) -> io.BytesIO:
    """Render Monthly Habit Calendar Matrix PNG in memory (< 50ms)."""
    n_rows = max(1, len(matrix.rows))
    days = matrix.days_in_month

    left_w = 215
    cell = 20
    gap = 4
    right_w = 135
    pad_x = 24
    header_h = 84
    day_hdr_h = 26
    row_h = 34
    footer_h = 56

    width = pad_x * 2 + left_w + days * (cell + gap) + right_w
    height = header_h + day_hdr_h + n_rows * row_h + footer_h

    with Image.new("RGB", (width, height), _BG) as img:
        draw = ImageDraw.Draw(img)

        # Top header banner
        draw.rounded_rectangle((14, 14, width - 14, header_h - 6), radius=12, fill=_CARD, outline=_BORDER, width=1)
        title_str = f"Monthly Habit Matrix - {_safe_ascii(matrix.month_label, 24, 'Month')}"
        draw.text((28, 24), title_str, fill=_TEXT, font=_font(20))
        sub_str = (
            f"User: {_safe_ascii(username, 24, 'User')}  |  "
            f"Habits: {len(matrix.rows)}  |  Overall Consistency: {matrix.overall_consistency_pct:.1f}%"
        )
        draw.text((28, 52), sub_str, fill=_SUBTEXT, font=_font(13))

        # Day numbers header (1..31)
        grid_x0 = pad_x + left_w
        y_day_hdr = header_h + 4
        draw.text((pad_x, y_day_hdr), "HABIT", fill=_SUBTEXT, font=_font(12))
        for d in range(1, days + 1):
            cx = grid_x0 + (d - 1) * (cell + gap)
            lbl = str(d)
            col = _COLOR_GOLD if matrix.today_day == d else _SUBTEXT
            draw.text((cx + (3 if d < 10 else 1), y_day_hdr), lbl, fill=col, font=_font(11))

        stats_x = grid_x0 + days * (cell + gap) + 12
        draw.text((stats_x, y_day_hdr), "STREAK / %", fill=_SUBTEXT, font=_font(12))

        # Rows
        y = header_h + day_hdr_h
        if not matrix.rows:
            draw.text((pad_x, y + 8), "No active habits yet. Use /habit create to begin!", fill=_SUBTEXT, font=_font(14))
        else:
            for idx, row in enumerate(matrix.rows):
                ry = y + idx * row_h
                if idx % 2 == 0:
                    draw.rounded_rectangle(
                        (16, ry - 3, width - 16, ry + row_h - 7),
                        radius=7,
                        fill=(35, 37, 42),
                    )
                tag = "[Q] " if row.habit_type == "quit" else ""
                lbl = f"#{row.habit_id} {tag}{_safe_ascii(row.name, 16, f'Habit {row.habit_id}')}"
                draw.text((pad_x, ry + 4), lbl, fill=_TEXT, font=_font(13))

                for d_idx, state in enumerate(row.day_states):
                    cx = grid_x0 + d_idx * (cell + gap)
                    box = (cx, ry + 2, cx + cell, ry + 2 + cell)
                    if state == "done":
                        draw.rounded_rectangle(box, radius=4, fill=_COLOR_DONE)
                    elif state == "stacked":
                        draw.rounded_rectangle(box, radius=4, fill=_COLOR_STACKED, outline=_COLOR_GOLD, width=2)
                    elif state == "skip":
                        draw.rounded_rectangle(box, radius=4, fill=_COLOR_SKIP)
                    elif state == "rest":
                        draw.rounded_rectangle(box, radius=4, fill=_COLOR_REST)
                    elif state == "missed":
                        draw.rounded_rectangle(box, radius=4, fill=_COLOR_MISSED)
                    else:
                        draw.rounded_rectangle(box, radius=4, fill=_COLOR_FUTURE, outline=_BORDER, width=1)

                stat_str = f"{row.current_streak}d | {row.consistency_pct:.0f}% | G:{row.grace_remaining}"
                draw.text((stats_x, ry + 5), stat_str, fill=_TEXT, font=_font(12))

        # Footer legend
        fy = height - footer_h + 16
        legend = [
            (_COLOR_DONE, "Done", None),
            (_COLOR_STACKED, "Stacked Chain", _COLOR_GOLD),
            (_COLOR_SKIP, "Grace Skip", None),
            (_COLOR_REST, "Rest Day", None),
            (_COLOR_MISSED, "Missed", None),
            (_COLOR_FUTURE, "Open/Future", _BORDER),
        ]
        lx = pad_x
        for fill_c, text_lbl, out_c in legend:
            draw.rounded_rectangle((lx, fy, lx + 14, fy + 14), radius=3, fill=fill_c, outline=out_c, width=2 if out_c else 0)
            draw.text((lx + 20, fy - 1), text_lbl, fill=_SUBTEXT, font=_font(12))
            lx += 28 + len(text_lbl) * 7 + 16

        buf = io.BytesIO()
        img.save(buf, format="PNG", optimize=True)
        buf.seek(0)
        return buf
