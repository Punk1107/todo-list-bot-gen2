"""
quests/boss_renderer.py — Pure Python Pillow Boss Battle Card PNG (920x560, Feature 36).

Draws procedural geometric boss crest, Phase 1/2/3 segmented HP bar, Weakness Tags,
Top Raiders damage table, and Latest Combat Damage Log.
"""
from __future__ import annotations

import io
import math
import re

from PIL import Image, ImageDraw, ImageFont

from quests.boss_service import GuildBossState

_BG = (22, 21, 28)
_CARD = (36, 35, 46)
_BORDER = (62, 60, 78)
_TEXT = (244, 244, 248)
_SUBTEXT = (156, 160, 178)
_RED = (237, 66, 69)
_ORANGE = (240, 150, 50)
_GOLD = (254, 231, 92)
_MINT = (87, 242, 135)
_PURPLE = (145, 95, 235)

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


def _safe_ascii(text: str, max_len: int = 28, fallback: str = "Boss") -> str:
    cleaned = _NON_ASCII_RE.sub("", str(text or "")).strip()
    if not cleaned:
        cleaned = fallback
    if len(cleaned) > max_len:
        return cleaned[: max(1, max_len - 2)].rstrip() + ".."
    return cleaned


def _draw_boss_emblem(draw: ImageDraw.ImageDraw, cx: int, cy: int, radius: int, phase: int) -> None:
    ring_col = _RED if phase == 3 else (_ORANGE if phase == 2 else _PURPLE)
    draw.ellipse((cx - radius, cy - radius, cx + radius, cy + radius), fill=(46, 34, 56), outline=ring_col, width=4)
    # Procedural geometric 8-point crown / crest
    pts = []
    for i in range(16):
        ang = (i * math.pi / 8.0) - math.pi / 2.0
        r = radius * (0.72 if i % 2 == 0 else 0.38)
        pts.append((cx + r * math.cos(ang), cy + r * math.sin(ang)))
    draw.polygon(pts, fill=ring_col, outline=_GOLD)
    # Glowing eyes
    draw.ellipse((cx - 18, cy - 8, cx - 6, cy + 4), fill=_GOLD)
    draw.ellipse((cx + 6, cy - 8, cx + 18, cy + 4), fill=_GOLD)


def render_boss_battle_card(boss: GuildBossState) -> io.BytesIO:
    """Render 920x560 Turn-Based Guild Boss Battle Card PNG in memory."""
    W, H = 920, 560
    with Image.new("RGB", (W, H), _BG) as img:
        draw = ImageDraw.Draw(img)

        # Top Boss Arena Header
        draw.rounded_rectangle((20, 20, W - 20, 212), radius=16, fill=_CARD, outline=_BORDER, width=2)
        _draw_boss_emblem(draw, 112, 116, 68, boss.phase)

        draw.text((206, 36), f"WEEKLY GUILD BOSS RAID  |  {boss.phase_label.upper()}", fill=_GOLD, font=_font(15))
        draw.text((206, 60), _safe_ascii(boss.name, 34, "Guild Boss"), fill=_TEXT, font=_font(30))

        # HP Bar with Phase 1/2/3 markers
        bar_x0, bar_y0, bar_x1, bar_y1 = 206, 108, W - 46, 138
        draw.rounded_rectangle((bar_x0, bar_y0, bar_x1, bar_y1), radius=10, fill=(24, 24, 32), outline=_BORDER, width=2)
        fill_w = int((bar_x1 - bar_x0 - 4) * (boss.hp_pct / 100.0))
        hp_col = _MINT if boss.phase == 1 else (_ORANGE if boss.phase == 2 else _RED)
        if fill_w > 0:
            draw.rounded_rectangle((bar_x0 + 2, bar_y0 + 2, bar_x0 + 2 + fill_w, bar_y1 - 2), radius=8, fill=hp_col)
        # Phase dividers at 33% and 66%
        for frac in (0.333, 0.666):
            px = int(bar_x0 + (bar_x1 - bar_x0) * frac)
            draw.line([(px, bar_y0), (px, bar_y1)], fill=_BG, width=2)

        hp_txt = f"HP: {boss.current_hp:,} / {boss.max_hp:,} ({boss.hp_pct:.1f}%)"
        draw.text((216, 115), hp_txt, fill=_TEXT, font=_font(14))

        # Weakness Tag Pills & Reward Pool
        wx = 206
        draw.text((wx, 152), "WEAKNESSES (2x CRIT):", fill=_SUBTEXT, font=_font(13))
        wx += 168
        tags_display = list(boss.weakness_tags[:4]) + ["P5-P7"]
        for tg in tags_display:
            lbl = f"#{_safe_ascii(tg, 12, 'tag')}" if tg != "P5-P7" else "P5-P7"
            pw = len(lbl) * 8 + 16
            if wx + pw > W - 40:
                break
            draw.rounded_rectangle((wx, 148, wx + pw, 172), radius=8, fill=(58, 36, 46), outline=_RED, width=1)
            draw.text((wx + 8, 153), lbl, fill=_GOLD, font=_font(12))
            wx += pw + 8

        draw.text(
            (206, 182),
            f"Bounty Pool (Shapley F123): {boss.reward_coins:,} Focus Coins  +  {boss.reward_exp:,} EXP",
            fill=_MINT,
            font=_font(14),
        )

        # Bottom Left: Top Raiders Leaderboard
        draw.rounded_rectangle((20, 232, 448, H - 24), radius=14, fill=_CARD, outline=_BORDER, width=2)
        draw.text((38, 248), "TOP RAIDERS (DAMAGE)", fill=_GOLD, font=_font(16))
        if not boss.top_raiders:
            draw.text((38, 286), "No strikes landed yet. Complete tasks or /quest boss attack!", fill=_SUBTEXT, font=_font(13))
        else:
            for idx, (uid, dmg, crits) in enumerate(boss.top_raiders[:7], start=1):
                ry = 282 + (idx - 1) * 34
                crit_s = f" ({crits} CRIT)" if crits else ""
                draw.text((38, ry), f"#{idx} User {uid[-6:]}", fill=_TEXT, font=_font(14))
                draw.text((220, ry), f"{dmg:,} DMG{crit_s}", fill=_MINT if idx == 1 else _SUBTEXT, font=_font(14))

        # Bottom Right: Recent Combat Damage Log
        draw.rounded_rectangle((468, 232, W - 20, H - 24), radius=14, fill=_CARD, outline=_BORDER, width=2)
        draw.text((486, 248), "RECENT COMBAT LOG", fill=_ORANGE, font=_font(16))
        if not boss.recent_hits:
            draw.text((486, 286), "Awaiting first strike...", fill=_SUBTEXT, font=_font(13))
        else:
            for idx, hit in enumerate(boss.recent_hits[:6]):
                ry = 282 + idx * 40
                badge = "[CRIT 2x]" if hit.is_crit else "[HIT]"
                col = _GOLD if hit.is_crit else _TEXT
                draw.text((486, ry), f"{badge} User {hit.user_id[-6:]} dealt {hit.damage:,} DMG", fill=col, font=_font(13))
                draw.text((486, ry + 17), _safe_ascii(hit.reason, 44, "Strike"), fill=_SUBTEXT, font=_font(11))

        buf = io.BytesIO()
        img.save(buf, format="PNG", optimize=True)
        buf.seek(0)
        return buf
