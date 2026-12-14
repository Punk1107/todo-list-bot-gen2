"""
visualization/studio_renderers.py — Gen 6.0 Pillar 8: Advanced Visualization Studio (Pillow Graphics).

100% Pure Python + Pillow in-memory PNG renderers (designed for asyncio.to_thread() < 60ms):
  - Feature 44: render_eisenhower_matrix_png   — 2x2 Visual Matrix (960x640) + WSJF (F99) + Pareto Frontier (F131)
  - Feature 45: render_kanban_swimlane_png     — 4-Column Board (1040x620) + Little's Law WIP Gauge (F102)
  - Feature 46: render_productivity_radar_png  — Dual-Polygon 6-Axis Radar Chart (920x560) This Month vs Last Month
  - Feature 47: render_cpm_dag_png             — Topological DAG & Critical Path (1040x600) + Betweenness (F109)
  - Feature 48: render_workload_capacity_png   — Capacity vs Burnout Threshold Bar Chart (960x560) + Jain/Gini (F107)
"""
from __future__ import annotations

from collections import defaultdict, deque
from datetime import datetime, timezone
import io
import math
import re
from typing import Any, Mapping, Optional, Sequence

from PIL import Image, ImageDraw, ImageFont

from visualization.studio_math import (
    LittlesLawWip,
    WorkloadFairnessStats,
    compute_pareto_frontier,
    compute_wsjf_score,
    urgency_score_from_deadline,
)

# Discord-inspired dark studio palette
_BG = (22, 24, 30)
_CARD = (35, 38, 47)
_CARD_ALT = (42, 46, 58)
_BORDER = (60, 65, 82)
_TEXT = (244, 246, 250)
_SUBTEXT = (152, 160, 178)
_MUTED = (110, 118, 134)

_RED = (237, 66, 69)
_BLURPLE = (88, 101, 242)
_MINT = (87, 242, 135)
_AMBER = (254, 231, 92)
_ORANGE = (240, 150, 50)
_CYAN = (0, 196, 204)
_SLATE = (130, 140, 158)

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


def _safe_ascii(text: str, max_len: int = 28, fallback: str = "Item") -> str:
    cleaned = _NON_ASCII_RE.sub("", str(text or "")).strip()
    if not cleaned:
        cleaned = fallback
    if len(cleaned) > max_len:
        return cleaned[: max(1, max_len - 2)].rstrip() + ".."
    return cleaned


def _prio_color(priority: int) -> tuple[int, int, int]:
    if priority >= 6:
        return _RED
    if priority >= 4:
        return _ORANGE
    if priority >= 2:
        return _BLURPLE
    return _SLATE


def _parse_dt_opt(raw: Any) -> Optional[datetime]:
    if raw is None:
        return None
    if isinstance(raw, datetime):
        return raw if raw.tzinfo is not None else raw.replace(tzinfo=timezone.utc)
    s = str(raw).strip()
    if not s or s.lower() in ("none", "no deadline", "null"):
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S%z", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d", "%d/%m/%Y %H:%M", "%d/%m/%Y"):
        try:
            dt = datetime.strptime(s, fmt)
            return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


# ── Feature 44: Eisenhower 2x2 Visual Matrix Poster PNG (960x640) ─────────────

def render_eisenhower_matrix_png(
    matrix: Any,
    *,
    scope_name: Optional[str] = None,
    username: str = "User",
) -> io.BytesIO:
    """Render 960x640 2x2 Eisenhower Decision Matrix PNG with WSJF (F99) & Pareto Frontier (F131)."""
    W, H = 960, 640
    with Image.new("RGB", (W, H), _BG) as img:
        draw = ImageDraw.Draw(img)

        q_groups = [
            ("Q1 · DO FIRST (Important & Urgent)", list(getattr(matrix, "q1_tasks", [])), _RED, (20, 86, 470, 344)),
            ("Q2 · SCHEDULE (Important & Not Urgent)", list(getattr(matrix, "q2_tasks", [])), _BLURPLE, (490, 86, W - 20, 344)),
            ("Q3 · DELEGATE (Urgent & Lower Priority)", list(getattr(matrix, "q3_tasks", [])), _AMBER, (20, 362, 470, H - 38)),
            ("Q4 · ELIMINATE / DEFER", list(getattr(matrix, "q4_tasks", [])), _SLATE, (490, 362, W - 20, H - 38)),
        ]

        all_tasks = [tk for _, tlist, _, _ in q_groups for tk in tlist]
        total = len(all_tasks)

        # Compute WSJF (F99) & 2D Pareto Frontier (F131) across all active matrix tasks
        wsjf_map: dict[int, float] = {}
        pareto_input: dict[int, tuple[float, float]] = {}
        now = datetime.now(timezone.utc)
        for tk in all_tasks:
            tid = int(getattr(tk, "task_id", 0))
            prio = int(getattr(tk, "priority", 0))
            dl = _parse_dt_opt(getattr(tk, "deadline", None))
            urg_score, hrs_left = urgency_score_from_deadline(dl, now=now)
            est = getattr(tk, "estimated_hours", None)
            wsjf = compute_wsjf_score(prio, hours_until_due=hrs_left, estimated_hours=est)
            wsjf_map[tid] = wsjf
            pareto_input[tid] = (wsjf, urg_score)

        pareto_ids = compute_pareto_frontier(pareto_input)

        # Top Header Bar
        draw.rounded_rectangle((20, 14, W - 20, 72), radius=12, fill=_CARD, outline=_BORDER, width=2)
        title_str = f"EISENHOWER 2x2 MATRIX  |  {_safe_ascii(scope_name or username, 30, 'Workspace')}"
        draw.text((36, 24), title_str, fill=_TEXT, font=_font(20))
        draw.text(
            (36, 49),
            f"Total Active: {total} tasks  |  Ranked by WSJF (F99)  |  [*] Pareto Frontier Optimal: {len(pareto_ids)} task(s) (F131)",
            fill=_SUBTEXT,
            font=_font(12),
        )

        for q_title, tlist, accent, (x0, y0, x1, y1) in q_groups:
            draw.rounded_rectangle((x0, y0, x1, y1), radius=12, fill=_CARD, outline=accent, width=2)
            draw.rounded_rectangle((x0, y0, x1, y0 + 34), radius=10, fill=_CARD_ALT)
            pct = round((len(tlist) / total) * 100.0, 1) if total > 0 else 0.0
            draw.text((x0 + 14, y0 + 9), q_title, fill=accent, font=_font(13))
            stat_s = f"{len(tlist)} ({pct:.0f}%)"
            draw.text((x1 - len(stat_s) * 8 - 14, y0 + 9), stat_s, fill=_TEXT, font=_font(13))

            ranked = sorted(tlist, key=lambda tk: (-wsjf_map.get(int(getattr(tk, "task_id", 0)), 0.0), int(getattr(tk, "task_id", 0))))
            if not ranked:
                draw.text((x0 + 16, y0 + 52), "No tasks in this quadrant.", fill=_MUTED, font=_font(13))
            else:
                for idx, tk in enumerate(ranked[:5]):
                    tid = int(getattr(tk, "task_id", 0))
                    prio = int(getattr(tk, "priority", 0))
                    w_sc = wsjf_map.get(tid, 0.0)
                    is_p = tid in pareto_ids
                    ry = y0 + 44 + idx * 40
                    draw.rounded_rectangle((x0 + 10, ry, x1 - 10, ry + 34), radius=7, fill=(28, 30, 38), outline=_AMBER if is_p else _BORDER, width=1)
                    p_col = _prio_color(prio)
                    draw.rounded_rectangle((x0 + 16, ry + 7, x0 + 44, ry + 26), radius=5, fill=p_col)
                    draw.text((x0 + 22, ry + 10), f"P{prio}", fill=_TEXT, font=_font(11))

                    lbl = _safe_ascii(str(getattr(tk, "task", f"Task #{tid}")), 28, f"Task {tid}")
                    star = "[*] " if is_p else ""
                    draw.text((x0 + 52, ry + 10), f"{star}#{tid} {lbl}", fill=_AMBER if is_p else _TEXT, font=_font(12))
                    wsjf_txt = f"W:{w_sc:.1f}"
                    draw.text((x1 - len(wsjf_txt) * 7 - 18, ry + 10), wsjf_txt, fill=_CYAN, font=_font(11))

        draw.text(
            (24, H - 24),
            "Advanced Visualization Studio  |  WSJF (Feature 99) + 2D Pareto Frontier (Feature 131)",
            fill=_MUTED,
            font=_font(12),
        )

        buf = io.BytesIO()
        img.save(buf, format="PNG", optimize=True)
        buf.seek(0)
        return buf


# ── Feature 45: Kanban Swimlane Snapshot PNG + Little's Law WIP (1040x620) ────

def render_kanban_swimlane_png(
    project_name: str,
    columns: Mapping[str, Sequence[Mapping[str, Any]]],
    *,
    wip_limit: int = 0,
    littles_wip: Optional[LittlesLawWip] = None,
) -> io.BytesIO:
    """Render 1040x620 4-Column Kanban Swimlane Snapshot PNG with Little's Law WIP Gauge (F102)."""
    W, H = 1040, 620
    with Image.new("RGB", (W, H), _BG) as img:
        draw = ImageDraw.Draw(img)

        col_specs = [
            ("pending", "PENDING", _SLATE),
            ("in_progress", "IN PROGRESS", _BLURPLE),
            ("blocked", "BLOCKED", _RED),
            ("completed", "COMPLETED", _MINT),
        ]
        wip_cur = len(columns.get("in_progress", ()))
        rec_wip = littles_wip.recommended_wip if littles_wip else 4
        eff_limit = wip_limit if wip_limit > 0 else rec_wip
        wip_over = wip_cur > eff_limit

        # Header + Little's Law WIP Bar
        draw.rounded_rectangle((18, 14, W - 18, 96), radius=14, fill=_CARD, outline=_BORDER, width=2)
        draw.text((34, 24), f"KANBAN SWIMLANE SNAPSHOT  |  {_safe_ascii(project_name, 34, 'Project')}", fill=_TEXT, font=_font(20))

        lam_str = f"lambda={littles_wip.throughput_per_day:.2f}/d, W={littles_wip.avg_cycle_days:.1f}d" if littles_wip else "Little's Law"
        wip_status = "OVER LIMIT!" if wip_over else "HEALTHY FLOW"
        draw.text(
            (34, 52),
            f"Current WIP: {wip_cur}  |  Little's Law Recommended WIP (F102): {rec_wip} ({lam_str})  |  Status: {wip_status}",
            fill=_RED if wip_over else _MINT,
            font=_font(13),
        )

        # Mini WIP gauge bar on right side of header
        gx0, gy0, gx1, gy1 = W - 260, 28, W - 36, 46
        draw.rounded_rectangle((gx0, gy0, gx1, gy1), radius=6, fill=(24, 26, 34), outline=_BORDER)
        fill_frac = min(1.0, wip_cur / max(1, eff_limit))
        gw = int((gx1 - gx0 - 4) * fill_frac)
        if gw > 0:
            draw.rounded_rectangle((gx0 + 2, gy0 + 2, gx0 + 2 + gw, gy1 - 2), radius=5, fill=_RED if wip_over else _MINT)
        draw.text((gx0, 52), f"WIP Utilization: {int(round((wip_cur / max(1, eff_limit)) * 100))}%", fill=_SUBTEXT, font=_font(12))

        # 4 Columns
        col_w = 238
        col_gap = 16
        start_x = 18
        top_y = 112
        bot_y = H - 34

        for idx, (key, title, accent) in enumerate(col_specs):
            x0 = start_x + idx * (col_w + col_gap)
            x1 = x0 + col_w
            items = list(columns.get(key, ()))
            draw.rounded_rectangle((x0, top_y, x1, bot_y), radius=12, fill=_CARD, outline=_BORDER, width=1)
            draw.rounded_rectangle((x0, top_y, x1, top_y + 34), radius=10, fill=_CARD_ALT)
            draw.line([(x0 + 4, top_y + 2), (x1 - 4, top_y + 2)], fill=accent, width=3)
            draw.text((x0 + 12, top_y + 10), f"{title}", fill=accent, font=_font(13))
            cnt_s = str(len(items))
            draw.text((x1 - len(cnt_s) * 8 - 14, top_y + 10), cnt_s, fill=_TEXT, font=_font(13))

            if not items:
                draw.text((x0 + 16, top_y + 52), "Empty column", fill=_MUTED, font=_font(12))
            else:
                for c_idx, tk in enumerate(items[:7]):
                    cy = top_y + 44 + c_idx * 58
                    prio = int(tk.get("priority") or 0)
                    tid = int(tk.get("task_id") or 0)
                    tname = _safe_ascii(str(tk.get("task") or f"Task #{tid}"), 23, f"Task {tid}")
                    overdue = bool(tk.get("is_overdue", False))
                    p_col = _prio_color(prio)

                    draw.rounded_rectangle(
                        (x0 + 8, cy, x1 - 8, cy + 50),
                        radius=8,
                        fill=(26, 28, 36),
                        outline=_RED if overdue else _BORDER,
                        width=2 if overdue else 1,
                    )
                    draw.rounded_rectangle((x0 + 14, cy + 7, x0 + 40, cy + 23), radius=4, fill=p_col)
                    draw.text((x0 + 18, cy + 9), f"P{prio}", fill=_TEXT, font=_font(10))
                    draw.text((x0 + 46, cy + 9), f"#{tid}", fill=_SUBTEXT, font=_font(11))
                    if overdue:
                        draw.text((x1 - 62, cy + 9), "OVERDUE", fill=_RED, font=_font(10))
                    draw.text((x0 + 14, cy + 28), tname, fill=_TEXT, font=_font(12))
                if len(items) > 7:
                    draw.text((x0 + 14, bot_y - 24), f"+{len(items) - 7} more tasks...", fill=_SUBTEXT, font=_font(11))

        draw.text((22, H - 22), "Kanban Swimlane Studio  |  Little's Law WIP Recommendation (Feature 102)", fill=_MUTED, font=_font(12))

        buf = io.BytesIO()
        img.save(buf, format="PNG", optimize=True)
        buf.seek(0)
        return buf


# ── Feature 46: 6-Axis Productivity Radar (Spider) Chart PNG (920x560) ────────

RADAR_AXES: tuple[str, ...] = (
    "Completion Speed",
    "Deep Focus",
    "On-Time Delivery",
    "Consistency",
    "Team Collaboration",
    "Estimation Accuracy",
)


def render_productivity_radar_png(
    username: str,
    current_scores: Mapping[str, float],
    previous_scores: Mapping[str, float],
    *,
    current_label: str = "This Month (30d)",
    previous_label: str = "Last Month",
) -> io.BytesIO:
    """Render 920x560 Dual-Polygon 6-Axis Productivity Radar Chart PNG."""
    W, H = 920, 560
    with Image.new("RGB", (W, H), _BG) as img:
        draw = ImageDraw.Draw(img)

        draw.rounded_rectangle((18, 14, W - 18, 74), radius=12, fill=_CARD, outline=_BORDER, width=2)
        draw.text((34, 24), f"6-AXIS PRODUCTIVITY RADAR  |  {_safe_ascii(username, 28, 'User')}", fill=_TEXT, font=_font(20))
        draw.text((34, 50), f"{current_label} (Mint/Blue) vs {previous_label} (Amber)", fill=_SUBTEXT, font=_font(12))

        # Left Radar Canvas
        draw.rounded_rectangle((18, 90, 536, H - 28), radius=14, fill=_CARD, outline=_BORDER, width=2)
        cx, cy, rad = 277, 314, 152

        for frac in (0.25, 0.50, 0.75, 1.0):
            ring = [
                (
                    cx + rad * frac * math.cos(i * math.pi / 3.0 - math.pi / 2.0),
                    cy + rad * frac * math.sin(i * math.pi / 3.0 - math.pi / 2.0),
                )
                for i in range(6)
            ]
            draw.polygon(ring, outline=(60, 65, 84))

        short_labels = ("Speed", "Focus", "On-Time", "Consistency", "Teamwork", "Estimation")
        cur_pts = []
        prev_pts = []
        for i, axis in enumerate(RADAR_AXES):
            ang = i * math.pi / 3.0 - math.pi / 2.0
            ex = cx + rad * math.cos(ang)
            ey = cy + rad * math.sin(ang)
            draw.line([(cx, cy), (ex, ey)], fill=(60, 65, 84), width=1)

            cv = max(5.0, min(100.0, float(current_scores.get(axis, 0.0)))) / 100.0
            pv = max(5.0, min(100.0, float(previous_scores.get(axis, 0.0)))) / 100.0
            cur_pts.append((cx + rad * cv * math.cos(ang), cy + rad * cv * math.sin(ang)))
            prev_pts.append((cx + rad * pv * math.cos(ang), cy + rad * pv * math.sin(ang)))

            lbl = short_labels[i]
            lx = cx + (rad + 30) * math.cos(ang) - len(lbl) * 3.6
            ly = cy + (rad + 20) * math.sin(ang) - 7
            draw.text((lx, ly), lbl, fill=_TEXT, font=_font(12))

        with Image.new("RGBA", (W, H), (0, 0, 0, 0)) as overlay:
            odraw = ImageDraw.Draw(overlay)
            odraw.polygon(prev_pts, fill=(254, 231, 92, 50), outline=(254, 231, 92, 220))
            odraw.polygon(cur_pts, fill=(88, 101, 242, 95), outline=(87, 242, 135, 255))
            with (
                img.convert("RGBA") as base_rgba,
                Image.alpha_composite(base_rgba, overlay) as composited,
                composited.convert("RGB") as blended,
            ):
                img.paste(blended)
        draw = ImageDraw.Draw(img)
        draw.polygon(prev_pts, outline=_AMBER)
        draw.polygon(cur_pts, outline=_MINT)
        for px, py in cur_pts:
            draw.ellipse((px - 4, py - 4, px + 4, py + 4), fill=_MINT, outline=_BG)

        # Right Breakdown Panel
        draw.rounded_rectangle((554, 90, W - 18, H - 28), radius=14, fill=_CARD, outline=_BORDER, width=2)
        draw.text((572, 108), "DIMENSION BREAKDOWN (0-100)", fill=_CYAN, font=_font(15))

        cur_avg = sum(float(current_scores.get(a, 0.0)) for a in RADAR_AXES) / 6.0
        prev_avg = sum(float(previous_scores.get(a, 0.0)) for a in RADAR_AXES) / 6.0
        avg_delta = cur_avg - prev_avg

        for idx, axis in enumerate(RADAR_AXES):
            cv = float(current_scores.get(axis, 0.0))
            pv = float(previous_scores.get(axis, 0.0))
            dlt = cv - pv
            ry = 144 + idx * 54
            draw.text((572, ry), axis, fill=_TEXT, font=_font(13))
            d_col = _MINT if dlt >= 0 else _RED
            draw.text((796, ry), f"{cv:4.1f} ({dlt:+4.1f})", fill=d_col, font=_font(13))
            # Mini bar
            draw.rounded_rectangle((572, ry + 20, W - 36, ry + 32), radius=5, fill=(26, 28, 36))
            bw = int((W - 36 - 572) * max(0.0, min(1.0, cv / 100.0)))
            if bw > 0:
                draw.rounded_rectangle((572, ry + 20, 572 + bw, ry + 32), radius=5, fill=_BLURPLE if dlt >= 0 else _ORANGE)

        draw.rounded_rectangle((572, H - 86, W - 36, H - 44), radius=8, fill=_CARD_ALT, outline=_BORDER)
        draw.text(
            (586, H - 72),
            f"Composite Index: {cur_avg:.1f}/100  ({avg_delta:+.1f} vs last month)",
            fill=_MINT if avg_delta >= 0 else _ORANGE,
            font=_font(13),
        )

        buf = io.BytesIO()
        img.save(buf, format="PNG", optimize=True)
        buf.seek(0)
        return buf


# ── Feature 47: Topological DAG & Critical Path Visualizer PNG (1040x600) ────

def render_cpm_dag_png(
    project_name: str,
    cpm_result: Any,
    betweenness: Optional[Mapping[str, float]] = None,
) -> io.BytesIO:
    """Render 1040x600 Topological DAG & Critical Path PNG highlighting Slack==0 & Betweenness (F109)."""
    W, H = 1040, 600
    with Image.new("RGB", (W, H), _BG) as img:
        draw = ImageDraw.Draw(img)

        nodes_map = getattr(cpm_result, "nodes", {}) or {}
        crit_set = set(getattr(cpm_result, "critical_path", []) or [])
        bc_map = dict(betweenness or {})
        max_bc = max(bc_map.values(), default=0.0)
        hub_ids = {
            nid for nid, val in bc_map.items() if max_bc > 0.0 and val >= max_bc * 0.75 and val > 0.0
        }

        draw.rounded_rectangle((18, 14, W - 18, 78), radius=12, fill=_CARD, outline=_BORDER, width=2)
        draw.text((34, 24), f"TOPOLOGICAL DAG & CRITICAL PATH  |  {_safe_ascii(project_name, 30, 'Project')}", fill=_TEXT, font=_font(20))
        tot_h = float(getattr(cpm_result, "total_duration_hours", 0.0) or 0.0)
        draw.text(
            (34, 52),
            f"Nodes: {len(nodes_map)}  |  Critical Path: {len(crit_set)} tasks ({tot_h:.1f}h)  |  Red = Critical (Slack=0)  |  Gold = High Betweenness Hub (F109)",
            fill=_SUBTEXT,
            font=_font(12),
        )

        if not nodes_map:
            draw.text((40, 140), "No active tasks / dependencies to plot on DAG.", fill=_SUBTEXT, font=_font(16))
            buf = io.BytesIO()
            img.save(buf, format="PNG", optimize=True)
            buf.seek(0)
            return buf

        # Topological level assignment (Kahn's depth)
        tids = sorted(nodes_map.keys())[:30]
        tid_set = set(tids)
        indeg: dict[int, int] = {tid: 0 for tid in tids}
        succs: dict[int, list[int]] = {tid: [] for tid in tids}
        for tid in tids:
            node = nodes_map[tid]
            for s in getattr(node, "successors", []):
                if s in tid_set and s != tid:
                    succs[tid].append(s)
                    indeg[s] += 1

        depth: dict[int, int] = {tid: 0 for tid in tids}
        q: deque[int] = deque([tid for tid in tids if indeg[tid] == 0])
        while q:
            u = q.popleft()
            for v in succs[u]:
                if depth[u] + 1 > depth[v]:
                    depth[v] = depth[u] + 1
                indeg[v] -= 1
                if indeg[v] == 0:
                    q.append(v)

        by_lvl: dict[int, list[int]] = defaultdict(list)
        for tid in tids:
            by_lvl[depth[tid]].append(tid)

        levels = sorted(by_lvl.keys())
        num_lvls = max(1, len(levels))
        box_w, box_h = 152, 54
        x_pad = 44
        y_top, y_bot = 104, H - 46
        x_step = (W - x_pad * 2 - box_w) / max(1, num_lvls - 1) if num_lvls > 1 else 0.0

        coords: dict[int, tuple[int, int]] = {}
        for l_idx, lyr in enumerate(levels):
            col = sorted(by_lvl[lyr])
            cx = int(x_pad + l_idx * x_step) if num_lvls > 1 else (W - box_w) // 2
            n_col = len(col)
            span_y = (y_bot - y_top - box_h)
            for r_idx, tid in enumerate(col):
                cy = int(y_top + (r_idx + 0.5) * (span_y / max(1, n_col))) if n_col > 1 else (y_top + y_bot - box_h) // 2
                coords[tid] = (cx, cy)

        # Draw dependency edges first
        for u in tids:
            ux, uy = coords[u]
            for v in succs[u]:
                vx, vy = coords[v]
                is_crit_edge = (u in crit_set) and (v in crit_set)
                ecol = _RED if is_crit_edge else (96, 104, 128)
                ew = 3 if is_crit_edge else 2
                sx, sy = ux + box_w, uy + box_h // 2
                tx, ty = vx, vy + box_h // 2
                draw.line([(sx, sy), (tx, ty)], fill=ecol, width=ew)
                # Arrowhead triangle
                ang = math.atan2(ty - sy, tx - sx)
                ah = 9
                p1 = (tx - ah * math.cos(ang - 0.45), ty - ah * math.sin(ang - 0.45))
                p2 = (tx - ah * math.cos(ang + 0.45), ty - ah * math.sin(ang + 0.45))
                draw.polygon([(tx, ty), p1, p2], fill=ecol)

        # Draw task node boxes
        for tid in tids:
            node = nodes_map[tid]
            x0, y0 = coords[tid]
            x1, y1 = x0 + box_w, y0 + box_h
            is_crit = tid in crit_set
            is_hub = f"task:{tid}" in hub_ids or str(tid) in hub_ids
            outline = _RED if is_crit else (_AMBER if is_hub else _BLURPLE)
            fill = (54, 28, 34) if is_crit else _CARD
            draw.rounded_rectangle((x0, y0, x1, y1), radius=9, fill=fill, outline=outline, width=3 if (is_crit or is_hub) else 2)

            tname = _safe_ascii(str(getattr(node, "task_name", getattr(node, "title", f"Task #{tid}"))), 18, f"Task {tid}")
            dur = float(getattr(node, "duration_hours", 0.0) or 0.0)
            slack = float(getattr(node, "slack", 0.0) or 0.0)
            hub_tag = " [HUB]" if is_hub else ""
            draw.text((x0 + 8, y0 + 8), f"#{tid} {tname[:14]}", fill=_TEXT, font=_font(12))
            draw.text((x0 + 8, y0 + 30), f"{dur:.1f}h | S:{slack:.1f}h{hub_tag}", fill=_AMBER if is_hub else (_RED if is_crit else _SUBTEXT), font=_font(11))

        draw.text((22, H - 24), "CPM Topological Visualizer  |  Critical Path (Slack=0) + Brandes Betweenness (Feature 109)", fill=_MUTED, font=_font(12))

        buf = io.BytesIO()
        img.save(buf, format="PNG", optimize=True)
        buf.seek(0)
        return buf


# ── Feature 48: Team Capacity vs Assigned Load Chart PNG (960x560) ────────────

def render_workload_capacity_png(
    scope_title: str,
    metrics: Sequence[Any],
    fairness: WorkloadFairnessStats,
    *,
    name_map: Optional[Mapping[str, str]] = None,
) -> io.BytesIO:
    """Render 960x560 Stacked Horizontal Bar Chart vs 100% Burnout Threshold + Jain/Gini (F107)."""
    W, H = 960, 560
    with Image.new("RGB", (W, H), _BG) as img:
        draw = ImageDraw.Draw(img)

        # Header + Jain's Fairness & Gini Strip
        draw.rounded_rectangle((18, 14, W - 18, 92), radius=12, fill=_CARD, outline=_BORDER, width=2)
        draw.text((34, 24), f"TEAM CAPACITY vs ASSIGNED LOAD  |  {_safe_ascii(scope_title, 30, 'Team')}", fill=_TEXT, font=_font(20))
        bal_col = _MINT if fairness.balance_label == "Balanced" else (_AMBER if fairness.balance_label == "Moderate Skew" else _RED)
        draw.text(
            (34, 56),
            f"Jain's Fairness (F107): {fairness.jain_index:.3f}  |  Gini Coeff: {fairness.gini_coeff:.3f}  |  Distribution: {fairness.balance_label}",
            fill=bal_col,
            font=_font(14),
        )

        # Chart Plot Box
        px0, py0, px1, py1 = 18, 108, W - 18, H - 36
        draw.rounded_rectangle((px0, py0, px1, py1), radius=14, fill=_CARD, outline=_BORDER, width=2)

        bar_x0 = 210
        bar_x1 = W - 130
        max_pct = 150.0  # X-axis spans 0% .. 150%
        span_w = bar_x1 - bar_x0

        # Vertical reference gridlines (0%, 50%, 100% Burnout Threshold, 150%)
        for tick in (0, 50, 100, 150):
            tx = int(bar_x0 + (tick / max_pct) * span_w)
            col = _RED if tick == 100 else (56, 60, 74)
            w = 3 if tick == 100 else 1
            draw.line([(tx, py0 + 28), (tx, py1 - 24)], fill=col, width=w)
            lbl = "100% BURNOUT" if tick == 100 else f"{tick}%"
            draw.text((tx - (38 if tick == 100 else 12), py0 + 10), lbl, fill=_RED if tick == 100 else _SUBTEXT, font=_font(11))

        rows = sorted(metrics, key=lambda m: -float(getattr(m, "workload_pct", 0.0)))[:10]
        if not rows:
            draw.text((44, py0 + 60), "No team workload data available.", fill=_SUBTEXT, font=_font(15))
        else:
            row_h = min(38, max(28, (py1 - py0 - 66) // max(1, len(rows))))
            for idx, m in enumerate(rows):
                ry = py0 + 38 + idx * row_h
                uid = str(getattr(m, "user_id", ""))
                disp = (name_map or {}).get(uid) or f"User {uid[-6:]}"
                pct = float(getattr(m, "workload_pct", 0.0))
                assigned = float(getattr(m, "assigned_estimated_hours", 0.0))
                cap = float(getattr(m, "weekly_capacity_hours", 40.0))
                cnt = int(getattr(m, "active_task_count", 0))

                draw.text((34, ry + 6), _safe_ascii(disp, 20, "Member"), fill=_TEXT, font=_font(13))
                draw.rounded_rectangle((bar_x0, ry + 4, bar_x1, ry + 24), radius=6, fill=(24, 26, 34))

                # Stacked fill: Safe portion (up to 100%) + Burnout overflow portion (> 100%)
                safe_pct = min(100.0, pct)
                safe_w = int((safe_pct / max_pct) * span_w)
                safe_col = _MINT if pct < 75.0 else (_AMBER if pct < 100.0 else _ORANGE)
                if safe_w > 0:
                    draw.rounded_rectangle((bar_x0, ry + 4, bar_x0 + safe_w, ry + 24), radius=6, fill=safe_col)

                if pct > 100.0:
                    over_end = int((min(max_pct, pct) / max_pct) * span_w)
                    x_100 = int((100.0 / max_pct) * span_w)
                    draw.rounded_rectangle((bar_x0 + x_100, ry + 4, bar_x0 + over_end, ry + 24), radius=4, fill=_RED)

                val_txt = f"{assigned:.1f}/{cap:.0f}h ({pct:.0f}%) [{cnt}]"
                draw.text((bar_x1 + 8, ry + 6), val_txt, fill=_RED if pct >= 100.0 else _TEXT, font=_font(11))

        draw.text(
            (22, H - 22),
            "Team Capacity Studio  |  100% Burnout Shield + Jain's Fairness & Gini Coefficient (Feature 107)",
            fill=_MUTED,
            font=_font(12),
        )

        buf = io.BytesIO()
        img.save(buf, format="PNG", optimize=True)
        buf.seek(0)
        return buf
