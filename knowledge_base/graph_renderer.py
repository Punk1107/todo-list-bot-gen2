"""
knowledge_base/graph_renderer.py — Pure Pillow Knowledge Graph Visualizer (Gen 6.0 Feature 49).

Renders a 1040x620 dark-studio Knowledge Graph PNG from [[slug]] / [[#task_id]] backlinks:
  - Highlights Keystone Docs ranked by PageRank (Feature 109) with gold halo + PR badge
  - Colors clusters detected by Louvain Modularity (Feature 128)
  - Distinguishes Wiki Doc nodes (circles) vs Linked Task nodes (rounded boxes)
"""
from __future__ import annotations

from collections import defaultdict
import io
import math
import re
from typing import Any, Mapping, Sequence

from PIL import Image, ImageDraw, ImageFont

_BG = (22, 24, 30)
_CARD = (34, 37, 47)
_BORDER = (60, 65, 82)
_TEXT = (244, 246, 250)
_SUBTEXT = (155, 163, 180)
_GOLD = (254, 215, 76)
_EDGE_COLOR = (105, 118, 148)
_TASK_FILL = (46, 56, 78)
_TASK_OUTLINE = (114, 137, 218)

_COMMUNITY_PALETTE: tuple[tuple[int, int, int], ...] = (
    (88, 101, 242),   # Blurple
    (87, 242, 135),   # Mint
    (0, 196, 204),    # Cyan
    (240, 150, 50),   # Orange
    (235, 69, 158),   # Fuchsia
    (168, 125, 255),  # Violet
    (237, 66, 69),    # Red
    (112, 200, 120),  # Sage
)

_NON_ASCII_RE = re.compile(r"[^\x20-\x7E]+")
_FONT_CACHE: dict[int, ImageFont.ImageFont | ImageFont.FreeTypeFont] = {}


def _font(size: int = 13) -> ImageFont.ImageFont | ImageFont.FreeTypeFont:
    cached = _FONT_CACHE.get(size)
    if cached is not None:
        return cached
    try:
        f = ImageFont.load_default(size=size)
    except TypeError:
        f = ImageFont.load_default()
    _FONT_CACHE[size] = f
    return f


def _safe_ascii(text: str, max_len: int = 20, fallback: str = "Doc") -> str:
    cleaned = _NON_ASCII_RE.sub("", str(text or "")).strip()
    if not cleaned:
        cleaned = fallback
    if len(cleaned) > max_len:
        return cleaned[: max(1, max_len - 2)].rstrip() + ".."
    return cleaned


def _draw_arrow(
    draw: ImageDraw.ImageDraw,
    x0: float,
    y0: float,
    x1: float,
    y1: float,
    *,
    trim_start: float = 22.0,
    trim_end: float = 24.0,
    color: tuple[int, int, int] = _EDGE_COLOR,
) -> None:
    dx = x1 - x0
    dy = y1 - y0
    dist = math.hypot(dx, dy)
    if dist < trim_start + trim_end + 4.0:
        return
    ux, uy = dx / dist, dy / dist
    sx, sy = x0 + ux * trim_start, y0 + uy * trim_start
    ex, ey = x1 - ux * trim_end, y1 - uy * trim_end
    draw.line([(sx, sy), (ex, ey)], fill=color, width=2)

    # Arrowhead
    ah = 8.0
    aw = 4.5
    px, py = -uy, ux
    tip = (ex, ey)
    left = (ex - ux * ah + px * aw, ey - uy * ah + py * aw)
    right = (ex - ux * ah - px * aw, ey - uy * ah - py * aw)
    draw.polygon([tip, left, right], fill=color)


def _layout_clustered_nodes(
    node_ids: Sequence[str],
    communities: Mapping[str, int],
    box: tuple[float, float, float, float],
) -> dict[str, tuple[float, float]]:
    """Deterministic community-clustered circular layout within ``box``."""
    x0, y0, x1, y1 = box
    cx = (x0 + x1) / 2.0
    cy = (y0 + y1) / 2.0
    rx = (x1 - x0) * 0.36
    ry = (y1 - y0) * 0.34

    if not node_ids:
        return {}
    if len(node_ids) == 1:
        return {node_ids[0]: (cx, cy)}

    groups: dict[int, list[str]] = defaultdict(list)
    for nid in node_ids:
        groups[int(communities.get(nid, 0))].append(nid)

    ordered_groups = sorted(groups.items(), key=lambda kv: (-len(kv[1]), kv[0]))
    num_groups = len(ordered_groups)
    pos: dict[str, tuple[float, float]] = {}

    if num_groups == 1:
        members = ordered_groups[0][1]
        n = len(members)
        for i, nid in enumerate(members):
            ang = (2.0 * math.pi * i / n) - math.pi / 2.0
            pos[nid] = (cx + rx * math.cos(ang), cy + ry * math.sin(ang))
        return pos

    for g_idx, (_cid, members) in enumerate(ordered_groups):
        g_ang = (2.0 * math.pi * g_idx / num_groups) - math.pi / 2.0
        gx = cx + rx * 0.72 * math.cos(g_ang)
        gy = cy + ry * 0.72 * math.sin(g_ang)
        m_cnt = len(members)
        if m_cnt == 1:
            pos[members[0]] = (gx, gy)
            continue
        sub_r = min(105.0, max(44.0, 26.0 * m_cnt))
        for m_idx, nid in enumerate(members):
            m_ang = g_ang + (2.0 * math.pi * m_idx / m_cnt)
            px = max(x0 + 55.0, min(x1 - 55.0, gx + sub_r * math.cos(m_ang)))
            py = max(y0 + 38.0, min(y1 - 38.0, gy + sub_r * 0.78 * math.sin(m_ang)))
            pos[nid] = (px, py)
    return pos


def render_knowledge_graph_png(
    scope_name: str,
    nodes: Sequence[Mapping[str, Any]],
    edges: Sequence[tuple[str, str]],
    pagerank: Mapping[str, float],
    communities: Mapping[str, int],
    *,
    modularity: float = 0.0,
) -> io.BytesIO:
    """
    Render a 1040x620 Knowledge Graph PNG.
    Each node dict: {"id": str, "label": str, "kind": "doc"|"task"}.
    """
    W, H = 1040, 620
    with Image.new("RGB", (W, H), _BG) as img:
        draw = ImageDraw.Draw(img)

        # Header bar
        draw.rounded_rectangle((18, 14, W - 18, 86), radius=14, fill=_CARD, outline=_BORDER, width=2)
        draw.text(
            (34, 24),
            f"WIKI KNOWLEDGE GRAPH  |  {_safe_ascii(scope_name, 36, 'Workspace')}",
            fill=_TEXT,
            font=_font(19),
        )
        num_comms = len(set(communities.values())) if communities else 0
        draw.text(
            (34, 52),
            f"Nodes: {len(nodes)}  |  Links: {len(edges)}  |  Louvain Clusters (F128): {num_comms} (Q={modularity:.2f})  |  Keystone Rank: PageRank (F109)",
            fill=_SUBTEXT,
            font=_font(13),
        )

        # Main canvas
        canvas_box = (18, 98, W - 18, H - 52)
        draw.rounded_rectangle(canvas_box, radius=14, fill=(26, 29, 38), outline=_BORDER, width=1)

        if not nodes:
            draw.text(
                (W // 2 - 180, H // 2 - 10),
                "No wiki documents or [[slug]] links found in this scope yet.",
                fill=_SUBTEXT,
                font=_font(15),
            )
        else:
            # Cap visual nodes to keep graph crisp
            ranked_nodes = sorted(
                nodes,
                key=lambda n: (-float(pagerank.get(n["id"], 0.0)), str(n["id"])),
            )[:32]
            visible_ids = [str(n["id"]) for n in ranked_nodes]
            visible_set = set(visible_ids)
            node_map = {str(n["id"]): n for n in ranked_nodes}

            pos = _layout_clustered_nodes(visible_ids, communities, (42.0, 118.0, W - 42.0, H - 72.0))

            # Determine top-3 Keystone Docs
            doc_ids_ranked = [nid for nid in visible_ids if node_map[nid].get("kind") == "doc"]
            keystone_ids = set(doc_ids_ranked[:3]) if len(doc_ids_ranked) >= 2 else set(doc_ids_ranked[:1])

            # Draw edges underneath nodes
            for src, dst in edges:
                if src in visible_set and dst in visible_set and src != dst:
                    x0, y0 = pos[src]
                    x1, y1 = pos[dst]
                    is_hot = (dst in keystone_ids)
                    _draw_arrow(
                        draw,
                        x0,
                        y0,
                        x1,
                        y1,
                        color=_GOLD if is_hot else _EDGE_COLOR,
                    )

            # Draw nodes on top
            max_pr = max((float(pagerank.get(nid, 0.0)) for nid in visible_ids), default=1.0) or 1.0
            for nid in visible_ids:
                nd = node_map[nid]
                x, y = pos[nid]
                kind = nd.get("kind", "doc")
                pr = float(pagerank.get(nid, 0.0))
                comm = int(communities.get(nid, 0))
                accent = _COMMUNITY_PALETTE[comm % len(_COMMUNITY_PALETTE)]
                label = _safe_ascii(str(nd.get("label") or nid), 18, "Node")

                if kind == "task":
                    bw, bh = 54, 16
                    draw.rounded_rectangle(
                        (x - bw, y - bh, x + bw, y + bh),
                        radius=8,
                        fill=_TASK_FILL,
                        outline=_TASK_OUTLINE,
                        width=2,
                    )
                    draw.text((x - bw + 8, y - 7), label, fill=_TEXT, font=_font(11))
                else:
                    r = int(17 + 12 * (pr / max_pr))
                    if nid in keystone_ids:
                        draw.ellipse((x - r - 4, y - r - 4, x + r + 4, y + r + 4), outline=_GOLD, width=2)
                    draw.ellipse((x - r, y - r, x + r, y + r), fill=_CARD, outline=accent, width=3)
                    pr_txt = f"{pr * 100:.0f}%"
                    draw.text((x - len(pr_txt) * 3.5, y - 6), pr_txt, fill=_GOLD if nid in keystone_ids else _TEXT, font=_font(11))
                    # Label pill underneath node
                    lw = max(46, len(label) * 7 + 12)
                    ly = y + r + 4
                    draw.rounded_rectangle((x - lw / 2, ly, x + lw / 2, ly + 18), radius=6, fill=(20, 22, 28), outline=_BORDER)
                    draw.text((x - lw / 2 + 6, ly + 2), label, fill=_TEXT, font=_font(11))

        # Footer Legend
        draw.text(
            (26, H - 36),
            "Gold Halo = Keystone Doc (Top PageRank)   |   Circle Color = Louvain Cluster   |   Rounded Box = Linked Task [[#id]]",
            fill=_SUBTEXT,
            font=_font(12),
        )

        buf = io.BytesIO()
        img.save(buf, format="PNG", optimize=True)
        buf.seek(0)
        return buf
