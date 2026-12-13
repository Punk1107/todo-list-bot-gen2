"""
portal/templates.py — 100% Zero-CDN Self-Contained HTML5/CSS3, SVG, Atom/RSS XML & Badge Renderers.

Security invariants:
  - EVERY user-supplied value is escaped via html.escape(val, quote=True) before HTML/SVG insertion.
  - Zero external CDN links, zero external fonts, zero third-party JS libraries.
  - Interactive SVG Mindmap inline script (GRAPH_INTERACTIVE_JS) is strictly < 3KB (< 3072 bytes).
  - RSS 2.0 and Atom 1.0 XML feeds are built exclusively via xml.etree.ElementTree.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
import html
import json
import xml.etree.ElementTree as ET

from portal.models import (
    BadgeMetricData,
    BoardViewData,
    FeedData,
    GraphViewData,
    InvoiceViewData,
    StatusPageData,
)

# ── Shared Escaping & Palette ─────────────────────────────────────────────────

def _esc(value: object) -> str:
    return html.escape("" if value is None else str(value), quote=True)


def _fmt_dt(dt: datetime | None, fmt: str = "%Y-%m-%d %H:%M UTC") -> str:
    if dt is None:
        return "—"
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).strftime(fmt)


def _priority_color(priority: int) -> str:
    if priority >= 6:
        return "#ed4245"
    if priority >= 4:
        return "#f0b232"
    if priority >= 2:
        return "#5865f2"
    return "#80848e"


CLUSTER_PALETTE = (
    "#5865f2",  # Blurple
    "#23a55a",  # Green
    "#f0b232",  # Gold
    "#eb459e",  # Fuchsia
    "#00a8fc",  # Cyan
    "#e67e22",  # Orange
    "#9b59b6",  # Purple
    "#1abc9c",  # Teal
)

_BASE_CSS = """
:root{--bg:#0f1117;--panel:#181b24;--card:#202432;--border:#2d3244;--text:#eef1f7;--muted:#9aa3b8;--accent:#5865f2;--ok:#23a55a;--warn:#f0b232;--bad:#ed4245}
*{box-sizing:border-box}
body{margin:0;font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Helvetica,Arial,sans-serif;background:var(--bg);color:var(--text);line-height:1.45}
.wrap{max-width:1360px;margin:0 auto;padding:20px}
header.top{display:flex;flex-wrap:wrap;justify-content:space-between;align-items:center;gap:12px;padding:16px 20px;background:var(--panel);border:1px solid var(--border);border-radius:14px;margin-bottom:18px}
header.top h1{margin:0;font-size:1.25rem}
.sub{color:var(--muted);font-size:.86rem;margin-top:2px}
.pill{display:inline-flex;align-items:center;gap:6px;padding:4px 10px;border-radius:999px;font-size:.76rem;font-weight:600;border:1px solid var(--border);background:var(--card)}
.badge-ok{color:#57f287;border-color:#23a55a66;background:#23a55a1f}
.badge-warn{color:#fee75c;border-color:#f0b23266;background:#f0b2321f}
.badge-bad{color:#ff7b7e;border-color:#ed424566;background:#ed42451f}
.kpi-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(180px,1fr));gap:12px;margin-bottom:18px}
.kpi{background:var(--panel);border:1px solid var(--border);border-radius:12px;padding:14px 16px}
.kpi .lbl{font-size:.78rem;color:var(--muted);text-transform:uppercase;letter-spacing:.04em}
.kpi .val{font-size:1.55rem;font-weight:700;margin-top:4px}
footer.foot{margin-top:24px;text-align:center;color:var(--muted);font-size:.78rem}
"""


# ── Error / Expired Page ──────────────────────────────────────────────────────

def render_error_html(title: str, message: str, status_code: int = 401) -> str:
    return (
        "<!doctype html><html lang='en'><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width,initial-scale=1'>"
        f"<title>{_esc(title)} · To-Do Bot Portal</title>"
        f"<style>{_BASE_CSS}"
        ".err{max-width:520px;margin:12vh auto;padding:28px;background:var(--panel);"
        "border:1px solid var(--border);border-radius:16px;text-align:center}"
        ".code{font-size:2.4rem;font-weight:800;color:var(--bad);margin-bottom:8px}"
        "</style></head><body><div class='err'>"
        f"<div class='code'>{int(status_code)}</div>"
        f"<h2>{_esc(title)}</h2>"
        f"<p class='sub'>{_esc(message)}</p>"
        "</div></body></html>"
    )


# ── Feature 17: Kanban & Gantt Board HTML ─────────────────────────────────────

def render_board_html(data: BoardViewData) -> str:
    cols = [
        ("Pending", "⏳ Pending", "#9aa3b8"),
        ("In_Progress", "🔄 In Progress", "#5865f2"),
        ("In_Review", "👀 In Review", "#f0b232"),
        ("Blocked", "🚫 Blocked", "#ed4245"),
        ("Completed", "✅ Completed", "#23a55a"),
    ]
    grouped: dict[str, list] = {k: [] for k, _, _ in cols}
    for task in data.tasks:
        grouped.setdefault(task.status, grouped["Pending"]).append(task)

    total = len(data.tasks)
    done_cnt = len(grouped["Completed"])
    overdue_cnt = sum(1 for t in data.tasks if t.is_overdue)
    pct = round((done_cnt / total) * 100.0, 1) if total > 0 else 0.0

    kanban_html_parts: list[str] = []
    for col_key, col_title, col_color in cols:
        cards: list[str] = []
        for task in grouped[col_key]:
            p_color = _priority_color(task.priority)
            due_txt = _fmt_dt(task.deadline, "%Y-%m-%d %H:%M") if task.deadline else "No deadline"
            overdue_cls = " overdue" if task.is_overdue else ""
            meta_bits = [f"<span class='tag' style='border-color:{p_color};color:{p_color}'>P{task.priority}</span>"]
            if task.story_points is not None:
                meta_bits.append(f"<span class='tag'>{task.story_points} SP</span>")
            if task.estimated_hours is not None:
                meta_bits.append(f"<span class='tag'>{task.estimated_hours:.1f}h</span>")
            if task.category:
                meta_bits.append(f"<span class='tag'>{_esc(task.category)}</span>")
            if task.epic_name:
                meta_bits.append(f"<span class='tag'>🎯 {_esc(task.epic_name)}</span>")
            if task.milestone_title:
                meta_bits.append(f"<span class='tag'>🏁 {_esc(task.milestone_title)}</span>")
            cards.append(
                f"<article class='card{overdue_cls}' data-p='{task.priority}' data-q='{_esc(task.title.lower())}'>"
                f"<div class='cid'>#{task.task_id}</div>"
                f"<div class='ctitle'>{_esc(task.title)}</div>"
                f"<div class='tags'>{''.join(meta_bits)}</div>"
                f"<div class='cdue'>📅 {_esc(due_txt)}</div>"
                "</article>"
            )
        body = "".join(cards) if cards else "<div class='empty'>No tasks</div>"
        kanban_html_parts.append(
            f"<section class='col'>"
            f"<div class='col-hdr' style='border-top:3px solid {col_color}'>"
            f"<span>{_esc(col_title)}</span><span class='cnt'>{len(grouped[col_key])}</span></div>"
            f"<div class='col-body'>{body}</div></section>"
        )

    # Gantt Timeline computation
    now = data.generated_at
    dated_tasks = [t for t in data.tasks if t.deadline is not None]
    if dated_tasks:
        starts = [t.created_at or (t.deadline - timedelta(days=3)) for t in dated_tasks if t.deadline]
        ends = [t.deadline for t in dated_tasks if t.deadline]
        min_dt = min(starts + [now - timedelta(days=1)])
        max_dt = max(ends + [now + timedelta(days=3)])
        span_sec = max(86400.0, (max_dt - min_dt).total_seconds())
        today_left = max(0.0, min(100.0, ((now - min_dt).total_seconds() / span_sec) * 100.0))

        gantt_rows: list[str] = []
        for task in sorted(dated_tasks, key=lambda x: x.deadline or now):
            assert task.deadline is not None
            t_start = task.created_at or (task.deadline - timedelta(days=2))
            if t_start > task.deadline:
                t_start = task.deadline - timedelta(hours=12)
            left_pct = max(0.0, min(98.0, ((t_start - min_dt).total_seconds() / span_sec) * 100.0))
            right_pct = max(left_pct + 2.0, min(100.0, ((task.deadline - min_dt).total_seconds() / span_sec) * 100.0))
            width_pct = max(2.0, right_pct - left_pct)
            bar_color = "#23a55a" if task.status == "Completed" else ("#ed4245" if task.is_overdue else _priority_color(task.priority))
            gantt_rows.append(
                "<div class='g-row'>"
                f"<div class='g-lbl' title='{_esc(task.title)}'>#{task.task_id} {_esc(task.title[:34])}</div>"
                "<div class='g-track'>"
                f"<div class='g-today' style='left:{today_left:.2f}%'></div>"
                f"<div class='g-bar' style='left:{left_pct:.2f}%;width:{width_pct:.2f}%;background:{bar_color}' "
                f"title='{_esc(task.title)} · Due {_esc(_fmt_dt(task.deadline, '%Y-%m-%d'))}'>"
                f"<span>{_esc(_fmt_dt(task.deadline, '%m/%d'))}</span></div>"
                "</div></div>"
            )
        gantt_body = (
            f"<div class='g-range'>Timeline: {_esc(_fmt_dt(min_dt, '%Y-%m-%d'))} → {_esc(_fmt_dt(max_dt, '%Y-%m-%d'))} "
            f"(red line = Today)</div>{''.join(gantt_rows)}"
        )
    else:
        gantt_body = "<div class='empty'>No tasks with deadlines to plot on Gantt chart.</div>"

    k_checked = "checked" if data.default_view != "gantt" else ""
    g_checked = "checked" if data.default_view == "gantt" else ""

    board_css = (
        _BASE_CSS
        + f":root{{--accent:{_esc(data.accent_color)}}}"
        ".tabs{display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin-bottom:14px}"
        ".tabs input[type=radio]{display:none}"
        ".tab-btn{cursor:pointer;padding:8px 16px;border-radius:10px;border:1px solid var(--border);background:var(--panel);font-weight:600;font-size:.88rem}"
        "#tab-k:checked ~ .tabs label[for=tab-k],#tab-g:checked ~ .tabs label[for=tab-g]{background:var(--accent);border-color:var(--accent);color:#fff}"
        ".view-k,.view-g{display:none}"
        "#tab-k:checked ~ .view-k{display:grid}"
        "#tab-g:checked ~ .view-g{display:block}"
        ".search-box{margin-left:auto;background:var(--panel);border:1px solid var(--border);color:var(--text);padding:8px 12px;border-radius:10px;min-width:220px}"
        ".view-k{grid-template-columns:repeat(5,minmax(240px,1fr));gap:14px;overflow-x:auto;padding-bottom:8px}"
        ".col{background:var(--panel);border:1px solid var(--border);border-radius:12px;display:flex;flex-direction:column;min-height:360px}"
        ".col-hdr{display:flex;justify-content:space-between;align-items:center;padding:12px 14px;font-weight:700;border-bottom:1px solid var(--border)}"
        ".cnt{background:var(--card);padding:2px 8px;border-radius:999px;font-size:.78rem}"
        ".col-body{padding:10px;display:flex;flex-direction:column;gap:10px}"
        ".card{background:var(--card);border:1px solid var(--border);border-radius:10px;padding:11px 12px}"
        ".card.overdue{border-left:3px solid var(--bad)}"
        ".cid{font-size:.72rem;color:var(--muted);font-weight:700}"
        ".ctitle{font-weight:600;font-size:.92rem;margin:3px 0 8px}"
        ".tags{display:flex;flex-wrap:wrap;gap:5px;margin-bottom:7px}"
        ".tag{font-size:.7rem;padding:2px 7px;border-radius:999px;border:1px solid var(--border);color:var(--muted)}"
        ".cdue{font-size:.75rem;color:var(--muted)}"
        ".empty{padding:24px;text-align:center;color:var(--muted);font-size:.86rem}"
        ".g-wrap{background:var(--panel);border:1px solid var(--border);border-radius:12px;padding:16px}"
        ".g-range{color:var(--muted);font-size:.82rem;margin-bottom:12px}"
        ".g-row{display:grid;grid-template-columns:230px 1fr;gap:12px;align-items:center;padding:7px 0;border-bottom:1px solid #252938}"
        ".g-lbl{font-size:.84rem;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}"
        ".g-track{position:relative;height:24px;background:var(--card);border-radius:6px;overflow:hidden}"
        ".g-today{position:absolute;top:0;bottom:0;width:2px;background:#ed4245;z-index:2}"
        ".g-bar{position:absolute;top:3px;height:18px;border-radius:5px;font-size:.7rem;font-weight:700;color:#fff;display:flex;align-items:center;padding:0 6px;white-space:nowrap;overflow:hidden}"
        "@media(max-width:900px){.view-k{grid-template-columns:repeat(5,82vw)}.g-row{grid-template-columns:130px 1fr}}"
    )

    filter_js = (
        "const q=document.getElementById('q');"
        "if(q){q.addEventListener('input',()=>{"
        "const v=q.value.trim().toLowerCase();"
        "document.querySelectorAll('.card').forEach(c=>{"
        "c.style.display=!v||c.dataset.q.includes(v)?'':'none';});});}"
    )

    return (
        "<!doctype html><html lang='en'><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width,initial-scale=1'>"
        f"<title>{_esc(data.title)} · Micro-Portal</title>"
        f"<style>{board_css}</style></head><body><div class='wrap'>"
        "<header class='top'><div>"
        f"<h1>{_esc(data.title)}</h1>"
        f"<div class='sub'>{_esc(data.subtitle)}</div>"
        "</div><div style='display:flex;gap:8px;flex-wrap:wrap'>"
        f"<span class='pill'>🔒 Signed View</span>"
        f"<span class='pill'>⏱ Expires {_esc(_fmt_dt(data.expires_at, '%H:%M UTC'))}</span>"
        "</div></header>"
        "<div class='kpi-grid'>"
        f"<div class='kpi'><div class='lbl'>Total Tasks</div><div class='val'>{total}</div></div>"
        f"<div class='kpi'><div class='lbl'>Completed</div><div class='val'>{done_cnt} ({pct:.1f}%)</div></div>"
        f"<div class='kpi'><div class='lbl'>In Progress</div><div class='val'>{len(grouped['In_Progress'])}</div></div>"
        f"<div class='kpi'><div class='lbl'>Overdue</div><div class='val' style='color:{'#ed4245' if overdue_cnt else '#23a55a'}'>{overdue_cnt}</div></div>"
        "</div>"
        f"<input type='radio' name='view' id='tab-k' {k_checked}>"
        f"<input type='radio' name='view' id='tab-g' {g_checked}>"
        "<div class='tabs'>"
        "<label class='tab-btn' for='tab-k'>🗂️ Kanban Board</label>"
        "<label class='tab-btn' for='tab-g'>📊 Gantt Timeline</label>"
        "<input id='q' class='search-box' type='search' placeholder='Filter tasks...'>"
        "</div>"
        f"<main class='view-k'>{''.join(kanban_html_parts)}</main>"
        f"<section class='view-g'><div class='g-wrap'>{gantt_body}</div></section>"
        f"<footer class='foot'>Generated {_esc(_fmt_dt(data.generated_at))} · Self-Contained Zero-CDN Micro-Portal</footer>"
        f"</div><script>{filter_js}</script></body></html>"
    )


# ── Feature 18: Project Health & SLA Status Page HTML ─────────────────────────

def render_status_html(data: StatusPageData) -> str:
    badge_cls = {
        "Operational": "badge-ok",
        "At Risk": "badge-warn",
        "Degraded": "badge-bad",
    }.get(data.overall_status, "badge-ok")

    sla_txt = f"{data.sla_compliance_pct:.1f}%" if data.sla_compliance_pct is not None else "N/A"
    sla_bar_pct = data.sla_compliance_pct if data.sla_compliance_pct is not None else 100.0
    sla_color = "#23a55a" if sla_bar_pct >= 95 else ("#f0b232" if sla_bar_pct >= 80 else "#ed4245")

    ms_cards: list[str] = []
    for ms in data.milestones:
        ms_cards.append(
            "<div class='item-card'>"
            "<div style='display:flex;justify-content:space-between;gap:8px'>"
            f"<strong>🏁 {_esc(ms.title)}</strong>"
            f"<span class='pill'>{ms.completed_tasks}/{ms.total_tasks} ({ms.progress_pct:.0f}%)</span>"
            "</div>"
            f"<div class='sub'>Target: {_esc(_fmt_dt(ms.target_date, '%Y-%m-%d'))} · Status: {_esc(ms.status)}</div>"
            f"<div class='bar'><div style='width:{ms.progress_pct:.1f}%;background:var(--accent)'></div></div>"
            "</div>"
        )
    ms_html = "".join(ms_cards) if ms_cards else "<div class='sub'>No milestones configured.</div>"

    blocker_rows: list[str] = []
    for b in data.blockers:
        blocker_rows.append(
            "<div class='item-card' style='border-left:3px solid var(--bad)'>"
            f"<div><strong>#{b.task_id} {_esc(b.title)}</strong></div>"
            f"<div class='sub'>Priority P{b.priority} · Status {_esc(b.status)} · "
            f"Blocked by {b.blocked_by_count} task(s) · Due {_esc(_fmt_dt(b.deadline, '%Y-%m-%d'))}</div>"
            "</div>"
        )
    blockers_html = "".join(blocker_rows) if blocker_rows else "<div class='sub'>✅ No open blockers.</div>"

    uptime_h = round(data.uptime_s / 3600.0, 1)
    status_css = (
        _BASE_CSS
        + f":root{{--accent:{_esc(data.accent_color)}}}"
        ".grid2{display:grid;grid-template-columns:repeat(auto-fit,minmax(320px,1fr));gap:16px}"
        ".sec{background:var(--panel);border:1px solid var(--border);border-radius:14px;padding:18px}"
        ".sec h2{margin:0 0 12px;font-size:1.05rem}"
        ".item-card{background:var(--card);border:1px solid var(--border);border-radius:10px;padding:12px;margin-bottom:10px}"
        ".bar{height:8px;background:#11141d;border-radius:999px;overflow:hidden;margin-top:8px}"
        ".bar>div{height:100%;border-radius:999px}"
    )

    return (
        "<!doctype html><html lang='en'><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width,initial-scale=1'>"
        f"<meta http-equiv='refresh' content='{int(data.refresh_seconds)}'>"
        f"<title>{_esc(data.project_name)} · Status Page</title>"
        f"<style>{status_css}</style></head><body><div class='wrap'>"
        "<header class='top'><div>"
        f"<h1>{_esc(data.project_emoji)} {_esc(data.project_name)} — Status</h1>"
        f"<div class='sub'>Read-only live health &amp; SLA status · Auto-refreshes every {int(data.refresh_seconds)}s</div>"
        "</div>"
        f"<span class='pill {badge_cls}'>● {_esc(data.overall_status)}</span>"
        "</header>"
        "<div class='kpi-grid'>"
        f"<div class='kpi'><div class='lbl'>SLA Compliance</div><div class='val' style='color:{sla_color}'>{_esc(sla_txt)}</div>"
        f"<div class='sub'>{data.sla_breached} breached / {data.sla_total} tracked</div></div>"
        f"<div class='kpi'><div class='lbl'>Open Blockers</div><div class='val'>{len(data.blockers)}</div></div>"
        f"<div class='kpi'><div class='lbl'>Task Progress</div><div class='val'>{data.completed_tasks}/{data.completed_tasks + data.open_tasks}</div></div>"
        f"<div class='kpi'><div class='lbl'>Runtime Health</div><div class='val'>{'OK' if data.bot_healthy else 'WARN'}</div>"
        f"<div class='sub'>DB {data.db_latency_ms:.1f}ms · Uptime {uptime_h}h</div></div>"
        "</div>"
        "<div class='grid2'>"
        f"<section class='sec'><h2>🏁 Milestones</h2>{ms_html}</section>"
        f"<section class='sec'><h2>🚧 Open Blockers</h2>{blockers_html}</section>"
        "</div>"
        f"<footer class='foot'>Last updated {_esc(_fmt_dt(data.generated_at))} · To-Do Bot Live Status Page</footer>"
        "</div></body></html>"
    )


# ── Feature 19: Interactive SVG Mindmap & Dependency Explorer (< 3KB JS) ──────

GRAPH_INTERACTIVE_JS = (
    "(function(){"
    "const s=document.getElementById('g'),i=document.getElementById('info');"
    "if(!s)return;"
    "const vb=s.viewBox.baseVal,ow=vb.width,oh=vb.height;"
    "let drag=0,sx=0,sy=0,vx=0,vy=0;"
    "function z(f,cx,cy){"
    "const nw=Math.max(240,Math.min(ow*3,vb.width*f));"
    "const nh=Math.max(160,Math.min(oh*3,vb.height*f));"
    "const r=nw/vb.width;"
    "vb.x=cx-(cx-vb.x)*r;vb.y=cy-(cy-vb.y)*r;vb.width=nw;vb.height=nh;}"
    "s.addEventListener('wheel',e=>{"
    "e.preventDefault();const r=s.getBoundingClientRect();"
    "const cx=vb.x+((e.clientX-r.left)/r.width)*vb.width;"
    "const cy=vb.y+((e.clientY-r.top)/r.height)*vb.height;"
    "z(e.deltaY>0?1.15:0.87,cx,cy);},{passive:false});"
    "s.addEventListener('pointerdown',e=>{"
    "if(e.target.closest('.node'))return;"
    "drag=1;sx=e.clientX;sy=e.clientY;vx=vb.x;vy=vb.y;s.setPointerCapture(e.pointerId);});"
    "s.addEventListener('pointermove',e=>{"
    "if(!drag)return;const r=s.getBoundingClientRect();"
    "vb.x=vx-(e.clientX-sx)*(vb.width/r.width);"
    "vb.y=vy-(e.clientY-sy)*(vb.height/r.height);});"
    "s.addEventListener('pointerup',()=>{drag=0;});"
    "document.getElementById('zi').onclick=()=>z(0.8,vb.x+vb.width/2,vb.y+vb.height/2);"
    "document.getElementById('zo').onclick=()=>z(1.25,vb.x+vb.width/2,vb.y+vb.height/2);"
    "document.getElementById('zr').onclick=()=>{vb.x=0;vb.y=0;vb.width=ow;vb.height=oh;};"
    "const meta=JSON.parse(document.getElementById('gm').textContent||'{}');"
    "s.querySelectorAll('.node').forEach(n=>n.addEventListener('click',()=>{"
    "const d=meta[n.dataset.id];if(!d||!i)return;"
    "i.textContent='';"
    "const rows=[['Node',d.l],['Type',d.k],['Status',d.s],['PageRank',d.pr],"
    "['Betweenness',d.bc],['Louvain Cluster','#'+d.c],['Blocks / Blocked By',d.bl+' / '+d.bb]];"
    "rows.forEach(([k,v])=>{const p=document.createElement('div');p.className='ir';"
    "const b=document.createElement('b');b.textContent=k+': ';p.append(b,document.createTextNode(String(v)));"
    "i.append(p);});}));"
    "})();"
)


def render_graph_html(data: GraphViewData) -> str:
    node_by_id = {n.node_id: n for n in data.nodes}
    edge_svgs: list[str] = []
    for e in data.edges:
        src = node_by_id.get(e.source)
        dst = node_by_id.get(e.target)
        if not src or not dst:
            continue
        x1, y1 = src.x + 85, src.y
        x2, y2 = dst.x - 85, dst.y
        mx = (x1 + x2) / 2.0
        stroke = "#f0b232" if e.edge_type == "dependency" else "#4a5168"
        dash = "" if e.edge_type == "dependency" else " stroke-dasharray='5 4'"
        marker = " url(#arr-dep)" if e.edge_type == "dependency" else " url(#arr-h)"
        edge_svgs.append(
            f"<path d='M {x1:.1f} {y1:.1f} C {mx:.1f} {y1:.1f}, {mx:.1f} {y2:.1f}, {x2:.1f} {y2:.1f}' "
            f"fill='none' stroke='{stroke}' stroke-width='{2.1 if e.edge_type == 'dependency' else 1.4}'{dash} "
            f"marker-end='{marker}' opacity='0.88'/>"
        )

    node_svgs: list[str] = []
    meta_map: dict[str, dict[str, object]] = {}
    for n in data.nodes:
        c_col = CLUSTER_PALETTE[n.cluster_id % len(CLUSTER_PALETTE)]
        rx = 16 if n.kind == "epic" else (12 if n.kind == "milestone" else 8)
        stroke_col = "#ffd166" if n.is_bottleneck else c_col
        stroke_w = 3.0 if n.is_bottleneck else 1.8
        icon = "🎯 " if n.kind == "epic" else ("🏁 " if n.kind == "milestone" else "")
        short_lbl = (icon + n.label)[:24] + ("…" if len(icon + n.label) > 24 else "")
        sub_txt = f"PR {n.pagerank:.3f} · BC {n.betweenness:.2f} · C{n.cluster_id}"
        glow = " filter='url(#glow)'" if n.is_bottleneck else ""
        node_svgs.append(
            f"<g class='node' data-id='{_esc(n.node_id)}' transform='translate({n.x - 85:.1f},{n.y - 26:.1f})' style='cursor:pointer'>"
            f"<rect width='170' height='52' rx='{rx}' fill='#1b1f2c' stroke='{stroke_col}' stroke-width='{stroke_w}'{glow}/>"
            f"<rect width='6' height='52' rx='3' fill='{c_col}'/>"
            f"<text x='14' y='21' fill='#eef1f7' font-size='11.5' font-weight='700'>{_esc(short_lbl)}</text>"
            f"<text x='14' y='38' fill='#9aa3b8' font-size='9.5'>{_esc(sub_txt)}</text>"
            + (
                "<circle cx='160' cy='10' r='5' fill='#ffd166'/>"
                if n.is_bottleneck
                else ""
            )
            + "</g>"
        )
        meta_map[n.node_id] = {
            "l": n.label,
            "k": n.kind,
            "s": n.status,
            "pr": n.pagerank,
            "bc": n.betweenness,
            "c": n.cluster_id,
            "bl": n.blocks_count,
            "bb": n.blocked_by_count,
        }

    # Prevent </script> breakout inside JSON data island
    safe_json = json.dumps(meta_map, separators=(",", ":")).replace("<", "\\u003c")

    legend_bits = [
        f"<span class='pill'><i style='display:inline-block;width:9px;height:9px;border-radius:50%;background:{CLUSTER_PALETTE[c % len(CLUSTER_PALETTE)]}'></i> Cluster #{c}</span>"
        for c in range(min(data.cluster_count, 8))
    ]

    graph_css = (
        _BASE_CSS
        + ".stage{display:grid;grid-template-columns:1fr 270px;gap:14px}"
        ".canvas{background:#121520;border:1px solid var(--border);border-radius:14px;overflow:hidden;position:relative;height:70vh;min-height:460px}"
        ".canvas svg{width:100%;height:100%;display:block;touch-action:none}"
        ".ctrl{position:absolute;top:12px;right:12px;display:flex;gap:6px}"
        ".ctrl button{background:var(--panel);color:var(--text);border:1px solid var(--border);border-radius:8px;padding:6px 10px;cursor:pointer;font-weight:700}"
        ".side{background:var(--panel);border:1px solid var(--border);border-radius:14px;padding:16px}"
        ".side h2{margin:0 0 10px;font-size:1rem}"
        ".ir{padding:6px 0;border-bottom:1px solid #262b3b;font-size:.86rem}"
        "@media(max-width:900px){.stage{grid-template-columns:1fr}}"
    )

    return (
        "<!doctype html><html lang='en'><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width,initial-scale=1'>"
        f"<title>{_esc(data.project_name)} · Dependency Graph</title>"
        f"<style>{graph_css}</style></head><body><div class='wrap'>"
        "<header class='top'><div>"
        f"<h1>🕸️ {_esc(data.project_name)} — Mindmap &amp; Dependency Explorer</h1>"
        f"<div class='sub'>{len(data.nodes)} nodes · {len(data.edges)} edges · "
        f"Louvain Q={data.modularity_q:.3f} ({data.cluster_count} clusters) · Gold ring = Top PageRank/Betweenness bottleneck</div>"
        "</div><div style='display:flex;gap:8px;flex-wrap:wrap'>"
        f"<span class='pill'>⏱ Expires {_esc(_fmt_dt(data.expires_at, '%H:%M UTC'))}</span>"
        "</div></header>"
        f"<div style='display:flex;gap:6px;flex-wrap:wrap;margin-bottom:12px'>{''.join(legend_bits)}</div>"
        "<div class='stage'><div class='canvas'>"
        "<div class='ctrl'><button id='zi' type='button'>+</button><button id='zo' type='button'>−</button><button id='zr' type='button'>Reset</button></div>"
        f"<svg id='g' viewBox='0 0 {int(data.width)} {int(data.height)}' xmlns='http://www.w3.org/2000/svg'>"
        "<defs>"
        "<marker id='arr-dep' viewBox='0 0 10 10' refX='9' refY='5' markerWidth='6' markerHeight='6' orient='auto-start-reverse'>"
        "<path d='M0,1 L10,5 L0,9 z' fill='#f0b232'/></marker>"
        "<marker id='arr-h' viewBox='0 0 10 10' refX='9' refY='5' markerWidth='5' markerHeight='5' orient='auto-start-reverse'>"
        "<path d='M0,1 L10,5 L0,9 z' fill='#4a5168'/></marker>"
        "<filter id='glow'><feDropShadow dx='0' dy='0' stdDeviation='3' flood-color='#ffd166' flood-opacity='0.65'/></filter>"
        "</defs>"
        f"<g>{''.join(edge_svgs)}</g><g>{''.join(node_svgs)}</g>"
        "</svg></div>"
        "<aside class='side'><h2>🔍 Node Inspector</h2>"
        "<div id='info' class='sub'>Click any Epic, Milestone, or Task node to inspect PageRank, Betweenness Centrality &amp; Louvain Cluster.</div>"
        "</aside></div>"
        f"<script id='gm' type='application/json'>{safe_json}</script>"
        f"<script>{GRAPH_INTERACTIVE_JS}</script>"
        "</div></body></html>"
    )


# ── Feature 20: Atom 1.0 & RSS 2.0 XML Feed ───────────────────────────────────

def render_feed_xml(data: FeedData, *, fmt: str = "atom") -> tuple[str, str]:
    """
    Build standard Atom 1.0 or RSS 2.0 XML via xml.etree.ElementTree.
    Returns (xml_string, content_type).
    """
    mode = "rss" if str(fmt).lower().strip() == "rss" else "atom"

    if mode == "rss":
        rss = ET.Element("rss", {"version": "2.0"})
        ch = ET.SubElement(rss, "channel")
        ET.SubElement(ch, "title").text = data.title
        ET.SubElement(ch, "description").text = data.subtitle
        ET.SubElement(ch, "link").text = data.self_url or "https://discord.com"
        ET.SubElement(ch, "lastBuildDate").text = format_datetime(data.updated_at.astimezone(timezone.utc), usegmt=True)
        for item in data.items:
            el = ET.SubElement(ch, "item")
            ET.SubElement(el, "guid", {"isPermaLink": "false"}).text = item.item_id
            ET.SubElement(el, "title").text = item.title
            ET.SubElement(el, "description").text = item.summary
            ET.SubElement(el, "category").text = item.category
            ET.SubElement(el, "pubDate").text = format_datetime(item.updated_at.astimezone(timezone.utc), usegmt=True)
        xml_str = ET.tostring(rss, encoding="unicode", xml_declaration=True)
        return xml_str, "application/rss+xml"

    # Atom 1.0 (RFC 4287)
    atom_ns = "http://www.w3.org/2005/Atom"
    feed = ET.Element("feed", {"xmlns": atom_ns})
    ET.SubElement(feed, "id").text = data.feed_id
    ET.SubElement(feed, "title").text = data.title
    ET.SubElement(feed, "subtitle").text = data.subtitle
    ET.SubElement(feed, "updated").text = data.updated_at.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    if data.self_url:
        ET.SubElement(feed, "link", {"href": data.self_url, "rel": "self"})
    for item in data.items:
        entry = ET.SubElement(feed, "entry")
        ET.SubElement(entry, "id").text = item.item_id
        ET.SubElement(entry, "title").text = item.title
        ET.SubElement(entry, "updated").text = item.updated_at.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        ET.SubElement(entry, "category", {"term": item.category})
        ET.SubElement(entry, "summary").text = item.summary
    xml_str = ET.tostring(feed, encoding="unicode", xml_declaration=True)
    return xml_str, "application/atom+xml"


# ── Feature 21: Client Timesheet & Invoice Print View HTML ────────────────────

def render_invoice_html(data: InvoiceViewData) -> str:
    cur = _esc(data.currency)
    member_rows = []
    for m in data.member_subtotals:
        member_rows.append(
            "<tr>"
            f"<td>{_esc(m.member_label)}</td>"
            f"<td class='num'>{m.billable_hours:.2f}h</td>"
            f"<td class='num'>{m.non_billable_hours:.2f}h</td>"
            f"<td class='num'>{cur} {m.hourly_rate:,.2f}</td>"
            f"<td class='num'><strong>{cur} {m.subtotal:,.2f}</strong></td>"
            "</tr>"
        )
    member_tbody = "".join(member_rows) or "<tr><td colspan='5' class='empty'>No logged hours in this period.</td></tr>"

    line_rows = []
    for item in data.line_items:
        bill_badge = "Billable" if item.is_billable else "Non-Billable"
        line_rows.append(
            "<tr>"
            f"<td>{_esc(_fmt_dt(item.logged_at, '%Y-%m-%d'))}</td>"
            f"<td>#{item.task_id} {_esc(item.task_title)}</td>"
            f"<td>{_esc(item.member_label)}</td>"
            f"<td>{_esc(item.note or '—')}</td>"
            f"<td>{bill_badge}</td>"
            f"<td class='num'>{item.hours_spent:.2f}h</td>"
            f"<td class='num'>{cur} {item.amount:,.2f}</td>"
            "</tr>"
        )
    line_tbody = "".join(line_rows) or "<tr><td colspan='7' class='empty'>No matching time log entries.</td></tr>"

    budget_note = (
        f"Budget: {cur} {data.budget:,.2f} ({(data.total_amount / data.budget) * 100:.1f}% utilized)"
        if data.budget > 0
        else "No fixed project budget set"
    )

    inv_css = (
        _BASE_CSS
        + ".sheet{background:#fff;color:#111827;border-radius:14px;padding:32px;max-width:980px;margin:0 auto;box-shadow:0 12px 32px rgba(0,0,0,.35)}"
        ".inv-top{display:flex;justify-content:space-between;align-items:flex-start;gap:16px;border-bottom:2px solid #e5e7eb;padding-bottom:18px;margin-bottom:20px}"
        ".inv-top h1{margin:0;font-size:1.5rem;color:#111827}"
        ".inv-meta{color:#4b5563;font-size:.86rem}"
        ".toolbar{max-width:980px;margin:0 auto 14px;display:flex;justify-content:space-between;align-items:center;gap:10px}"
        ".btn-print{background:#5865f2;color:#fff;border:none;border-radius:10px;padding:10px 18px;font-weight:700;cursor:pointer}"
        "table{width:100%;border-collapse:collapse;margin:12px 0 24px;font-size:.88rem}"
        "th,td{padding:9px 10px;border-bottom:1px solid #e5e7eb;text-align:left}"
        "th{background:#f3f4f6;color:#374151;font-size:.78rem;text-transform:uppercase;letter-spacing:.03em}"
        ".num{text-align:right;font-variant-numeric:tabular-nums}"
        ".totals{display:flex;justify-content:flex-end}"
        ".totals-box{min-width:280px;background:#f9fafb;border:1px solid #e5e7eb;border-radius:10px;padding:14px 18px}"
        ".trow{display:flex;justify-content:space-between;padding:4px 0;font-size:.92rem}"
        ".trow.grand{border-top:2px solid #111827;margin-top:8px;padding-top:8px;font-size:1.1rem;font-weight:800}"
        ".empty{text-align:center;color:#6b7280;padding:18px}"
        "@media print{"
        "body{background:#fff!important;color:#000!important}"
        ".no-print{display:none!important}"
        ".wrap{padding:0!important}"
        ".sheet{box-shadow:none!important;border-radius:0!important;padding:0!important;max-width:none!important}"
        "tr,section,.totals-box{break-inside:avoid}"
        "}"
    )

    return (
        "<!doctype html><html lang='en'><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width,initial-scale=1'>"
        f"<title>{_esc(data.invoice_number)} · {_esc(data.project_name)}</title>"
        f"<style>{inv_css}</style></head><body><div class='wrap'>"
        "<div class='toolbar no-print'>"
        f"<span class='pill'>🔒 Signed Print View · Expires {_esc(_fmt_dt(data.expires_at, '%H:%M UTC'))}</span>"
        "<button class='btn-print' type='button' onclick='window.print()'>🖨️ Print / Save as PDF</button>"
        "</div>"
        "<main class='sheet'>"
        "<div class='inv-top'><div>"
        "<h1>TIMESHEET &amp; INVOICE STATEMENT</h1>"
        f"<div class='inv-meta'><strong>{_esc(data.project_name)}</strong> (Project #{data.project_id})</div>"
        f"<div class='inv-meta'>{_esc(budget_note)}</div>"
        "</div><div style='text-align:right'>"
        f"<div style='font-size:1.1rem;font-weight:800'>{_esc(data.invoice_number)}</div>"
        f"<div class='inv-meta'>Period: {_esc(_fmt_dt(data.period_start, '%Y-%m-%d'))} → {_esc(_fmt_dt(data.period_end, '%Y-%m-%d'))} ({data.period_days}d)</div>"
        f"<div class='inv-meta'>Issued: {_esc(_fmt_dt(data.generated_at, '%Y-%m-%d %H:%M UTC'))}</div>"
        "</div></div>"
        "<section><h3>Member Summary</h3>"
        "<table><thead><tr><th>Member</th><th class='num'>Billable</th><th class='num'>Non-Billable</th>"
        "<th class='num'>Hourly Rate</th><th class='num'>Subtotal</th></tr></thead>"
        f"<tbody>{member_tbody}</tbody></table></section>"
        "<section><h3>Itemized Time Logs</h3>"
        "<table><thead><tr><th>Date</th><th>Task</th><th>Member</th><th>Note</th><th>Type</th>"
        "<th class='num'>Hours</th><th class='num'>Amount</th></tr></thead>"
        f"<tbody>{line_tbody}</tbody></table></section>"
        "<div class='totals'><div class='totals-box'>"
        f"<div class='trow'><span>Billable Hours</span><span>{data.total_billable_hours:.2f}h</span></div>"
        f"<div class='trow'><span>Non-Billable Hours</span><span>{data.total_non_billable_hours:.2f}h</span></div>"
        f"<div class='trow grand'><span>Total Due</span><span>{cur} {data.total_amount:,.2f}</span></div>"
        "</div></div>"
        "</main></div></body></html>"
    )


# ── Feature 22: Dynamic Pure Python SVG Status Badges ─────────────────────────

def _estimate_text_px(text: str) -> int:
    # Deterministic character width estimate for Verdana/DejaVu Sans 11px
    return max(28, int(len(text) * 6.8 + 14))


def render_badge_svg(badge: BadgeMetricData) -> str:
    label = _esc(badge.label)
    value = _esc(badge.value)
    color = _esc(badge.color_hex)

    lw = _estimate_text_px(badge.label)
    rw = _estimate_text_px(badge.value)
    tw = lw + rw
    lx = lw / 2.0
    rx = lw + rw / 2.0

    return (
        f"<svg xmlns='http://www.w3.org/2000/svg' width='{tw}' height='20' role='img' aria-label='{label}: {value}'>"
        f"<title>{label}: {value}</title>"
        "<linearGradient id='s' x2='0' y2='100%'>"
        "<stop offset='0' stop-color='#bbb' stop-opacity='.1'/>"
        "<stop offset='1' stop-opacity='.1'/></linearGradient>"
        f"<clipPath id='r'><rect width='{tw}' height='20' rx='3' fill='#fff'/></clipPath>"
        "<g clip-path='url(#r)'>"
        f"<rect width='{lw}' height='20' fill='#555'/>"
        f"<rect x='{lw}' width='{rw}' height='20' fill='{color}'/>"
        f"<rect width='{tw}' height='20' fill='url(#s)'/>"
        "</g>"
        "<g fill='#fff' text-anchor='middle' font-family='Verdana,Geneva,DejaVu Sans,sans-serif' font-size='11'>"
        f"<text x='{lx:.1f}' y='15' fill='#010101' fill-opacity='.3'>{label}</text>"
        f"<text x='{lx:.1f}' y='14'>{label}</text>"
        f"<text x='{rx:.1f}' y='15' fill='#010101' fill-opacity='.3'>{value}</text>"
        f"<text x='{rx:.1f}' y='14'>{value}</text>"
        "</g></svg>"
    )
