"""
gamification/card_renderer.py — Feature 42: Pure Python Pillow RPG Character & 6-Axis Stats Card PNG (920x560).

Renders a shareable dark-RPG character sheet featuring:
  - Character Name, Custom/RPG Title, Level & EXP Progress Bar
  - Focus Coins Balance, Streak & Glicko-2 Duel Rating
  - 6-Axis Hex Radar Stats Chart (Speed, Focus, Consistency, Teamwork, Quality, Boss Slaying)
  - 4-Branch Talent Tree Allocation & Badge Loadout
"""
from __future__ import annotations

import io
import math
import re
from typing import Mapping, Sequence

from PIL import Image, ImageDraw, ImageFont

_BG = (20, 21, 28)
_CARD = (34, 36, 46)
_BORDER = (60, 64, 82)
_TEXT = (244, 245, 248)
_SUBTEXT = (152, 158, 174)
_BLURPLE = (88, 101, 242)
_MINT = (87, 242, 135)
_GOLD = (254, 231, 92)
_CYAN = (0, 196, 204)
_PURPLE = (155, 89, 182)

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


def _safe_ascii(text: str, max_len: int = 28, fallback: str = "Hero") -> str:
    cleaned = _NON_ASCII_RE.sub("", str(text or "")).strip()
    if not cleaned:
        cleaned = fallback
    if len(cleaned) > max_len:
        return cleaned[: max(1, max_len - 2)].rstrip() + ".."
    return cleaned


def _draw_6axis_radar(
    base: Image.Image,
    draw: ImageDraw.ImageDraw,
    cx: int,
    cy: int,
    radius: int,
    axes: Sequence[tuple[str, float]],
) -> None:
    """Draw a clean 6-axis hexagonal radar polygon with translucent fill."""
    n = 6
    # Concentric hex rings (25%, 50%, 75%, 100%)
    for frac in (0.25, 0.50, 0.75, 1.0):
        pts = [
            (
                cx + radius * frac * math.cos(i * math.pi / 3.0 - math.pi / 2.0),
                cy + radius * frac * math.sin(i * math.pi / 3.0 - math.pi / 2.0),
            )
            for i in range(n)
        ]
        draw.polygon(pts, outline=(58, 62, 78))

    # Spoke lines & axis labels
    stat_pts = []
    for i, (lbl, raw_val) in enumerate(axes[:6]):
        ang = i * math.pi / 3.0 - math.pi / 2.0
        ex = cx + radius * math.cos(ang)
        ey = cy + radius * math.sin(ang)
        draw.line([(cx, cy), (ex, ey)], fill=(58, 62, 78), width=1)

        val = max(0.08, min(1.0, float(raw_val) / 100.0))
        stat_pts.append((cx + radius * val * math.cos(ang), cy + radius * val * math.sin(ang)))

        lx = cx + (radius + 26) * math.cos(ang) - len(lbl) * 3.5
        ly = cy + (radius + 18) * math.sin(ang) - 7
        draw.text((lx, ly), f"{lbl}", fill=_SUBTEXT, font=_font(12))

    # Translucent stat polygon overlay
    with Image.new("RGBA", base.size, (0, 0, 0, 0)) as overlay:
        odraw = ImageDraw.Draw(overlay)
        odraw.polygon(stat_pts, fill=(88, 101, 242, 95), outline=(87, 242, 135, 255))
        with (
            base.convert("RGBA") as base_rgba,
            Image.alpha_composite(base_rgba, overlay) as composited,
            composited.convert("RGB") as blended,
        ):
            base.paste(blended)
    draw_after = ImageDraw.Draw(base)
    draw_after.polygon(stat_pts, outline=_MINT)
    for px, py in stat_pts:
        draw_after.ellipse((px - 4, py - 4, px + 4, py + 4), fill=_GOLD, outline=_BG)


def render_rpg_character_card(
    *,
    username: str,
    title: str,
    level: int,
    total_exp: int,
    current_level_exp: int,
    next_level_exp: int,
    progress_pct: float,
    focus_coins: int,
    streak_days: int,
    duel_rating: float,
    stats_6axis: Mapping[str, float],
    talents: Mapping[str, int],
    badges: Sequence[str],
) -> io.BytesIO:
    """Render a 920x560 RPG Character & 6-Axis Stats Card PNG in memory."""
    W, H = 920, 560
    with Image.new("RGB", (W, H), _BG) as img:
        draw = ImageDraw.Draw(img)

        # Top Identity Banner
        draw.rounded_rectangle((20, 20, W - 20, 148), radius=16, fill=_CARD, outline=_BORDER, width=2)
        # Level crest circle
        draw.ellipse((38, 36, 130, 128), fill=(46, 52, 86), outline=_GOLD, width=4)
        draw.text((64, 52), "LV", fill=_GOLD, font=_font(14))
        lvl_s = str(level)
        draw.text((64 - (len(lvl_s) - 1) * 8, 72), lvl_s, fill=_TEXT, font=_font(32))

        draw.text((152, 34), _safe_ascii(username, 28, "Adventurer"), fill=_TEXT, font=_font(28))
        draw.text((152, 68), _safe_ascii(title, 36, "Task Initiate"), fill=_GOLD, font=_font(16))

        # EXP Bar
        bx0, by0, bx1, by1 = 152, 98, 620, 122
        draw.rounded_rectangle((bx0, by0, bx1, by1), radius=8, fill=(22, 24, 32), outline=_BORDER, width=1)
        fw = int((bx1 - bx0 - 4) * max(0.0, min(1.0, progress_pct / 100.0)))
        if fw > 0:
            draw.rounded_rectangle((bx0 + 2, by0 + 2, bx0 + 2 + fw, by1 - 2), radius=6, fill=_BLURPLE)
        draw.text(
            (bx0 + 10, by0 + 4),
            f"EXP {current_level_exp:,}/{next_level_exp:,} ({progress_pct:.1f}%)  |  Total: {total_exp:,}",
            fill=_TEXT,
            font=_font(12),
        )

        # Right Economy Strip
        draw.text((654, 38), f"COINS:  {focus_coins:,}", fill=_GOLD, font=_font(18))
        draw.text((654, 68), f"STREAK: {streak_days}d", fill=_MINT, font=_font(17))
        draw.text((654, 98), f"DUEL:   {duel_rating:.0f} Elo", fill=_CYAN, font=_font(16))

        # Left Panel: 6-Axis Radar Chart
        draw.rounded_rectangle((20, 168, 456, H - 22), radius=16, fill=_CARD, outline=_BORDER, width=2)
        draw.text((40, 184), "6-AXIS PRODUCTIVITY RADAR", fill=_CYAN, font=_font(15))
        axes = [
            ("Speed", float(stats_6axis.get("Speed", 40))),
            ("Focus", float(stats_6axis.get("Focus", 40))),
            ("Streak", float(stats_6axis.get("Consistency", 40))),
            ("Team", float(stats_6axis.get("Teamwork", 40))),
            ("Quality", float(stats_6axis.get("Quality", 40))),
            ("Raids", float(stats_6axis.get("Boss", 40))),
        ]
        _draw_6axis_radar(img, draw, 238, 368, 118, axes)

        # Refresh draw handle after alpha composite
        draw = ImageDraw.Draw(img)

        # Right Top Panel: 4-Branch Talent Tree
        draw.rounded_rectangle((476, 168, W - 20, 364), radius=16, fill=_CARD, outline=_BORDER, width=2)
        draw.text((496, 184), "TALENT SKILL TREE (4 BRANCHES)", fill=_GOLD, font=_font(15))
        t_list = [
            ("Sprinter", int(talents.get("sprinter", 0)), _MINT),
            ("Deep Monk", int(talents.get("deep_monk", 0)), _CYAN),
            ("Guild Paladin", int(talents.get("guild_paladin", 0)), _PURPLE),
            ("Knowledge Sage", int(talents.get("knowledge_sage", 0)), _GOLD),
        ]
        for idx, (tname, tlvl, tcol) in enumerate(t_list):
            ty = 216 + idx * 34
            draw.text((496, ty), f"{tname:<15}", fill=_TEXT, font=_font(14))
            for pip in range(5):
                px0 = 640 + pip * 34
                fill_p = tcol if pip < tlvl else (26, 28, 36)
                draw.rounded_rectangle((px0, ty + 2, px0 + 26, ty + 18), radius=4, fill=fill_p, outline=_BORDER)
            draw.text((822, ty), f"{tlvl}/5", fill=_SUBTEXT, font=_font(13))

        # Right Bottom Panel: Badge Loadout
        draw.rounded_rectangle((476, 382, W - 20, H - 22), radius=16, fill=_CARD, outline=_BORDER, width=2)
        draw.text((496, 398), f"BADGE LOADOUT ({len(badges)})", fill=_MINT, font=_font(15))
        if not badges:
            draw.text((496, 434), "Complete quests, habits & milestones to unlock badges!", fill=_SUBTEXT, font=_font(13))
        else:
            bx, by = 496, 432
            for b in badges[:8]:
                lbl = _safe_ascii(str(b), 18, "Badge")
                pw = len(lbl) * 8 + 18
                if bx + pw > W - 36:
                    bx = 496
                    by += 32
                if by > H - 48:
                    break
                draw.rounded_rectangle((bx, by, bx + pw, by + 24), radius=8, fill=(46, 50, 68), outline=_BLURPLE, width=1)
                draw.text((bx + 9, by + 5), lbl, fill=_TEXT, font=_font(12))
                bx += pw + 8

        buf = io.BytesIO()
        img.save(buf, format="PNG", optimize=True)
        buf.seek(0)
        return buf
