"""
portal/routes.py — aiohttp HTTP route handlers & security guards for Pillar 4 Micro-Portal.

Mounted endpoints (via register_portal_routes(app) in utils/webserver.py):
  GET /portal/board?token=...              (Feature 17 — HMAC-signed Kanban & Gantt HTML)
  GET /portal/status/{token}               (Feature 18 — Rotatable read-only Status Page HTML)
  GET /portal/graph?token=...              (Feature 19 — HMAC-signed Interactive SVG Graph HTML)
  GET /feed/{token}.xml[?format=atom|rss]  (Feature 20 — Authenticated Atom 1.0 / RSS 2.0 XML)
  GET /portal/invoice?token=...            (Feature 21 — HMAC-signed Printable Invoice HTML)
  GET /badge/{token}/{metric}.svg          (Feature 22 — Live Dynamic SVG Status Badges)
"""
from __future__ import annotations

import asyncio
from collections import OrderedDict, deque
from datetime import datetime, timezone
import logging
import os
import time
from typing import Optional

from aiohttp import web

from portal.service import (
    VALID_BADGE_METRICS,
    build_badge_metric,
    build_board_data,
    build_feed_data,
    build_graph_data,
    build_invoice_data,
    build_status_page_data,
)
from portal.templates import (
    render_badge_svg,
    render_board_html,
    render_error_html,
    render_feed_xml,
    render_graph_html,
    render_invoice_html,
    render_status_html,
)
from portal.tokens import (
    PortalTokenError,
    resolve_rotatable_token,
    verify_ephemeral_token,
)

log = logging.getLogger(__name__)

# ── Per-IP Sliding-Window Rate Limiter & Concurrency Guard ────────────────────

_PORTAL_RATE_WINDOW_SEC = 60.0
_PORTAL_RATE_LIMIT_PER_IP = 60
_PORTAL_RATE_MAX_IPS = 4096
_portal_ip_hits: OrderedDict[str, deque[float]] = OrderedDict()
_portal_sem: Optional[asyncio.Semaphore] = None

_HTML_SECURITY_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'none'; "
        "style-src 'unsafe-inline'; "
        "script-src 'unsafe-inline'; "
        "img-src 'self' data:; "
        "font-src 'none'; "
        "connect-src 'none'; "
        "frame-ancestors 'none'; "
        "base-uri 'none'; "
        "form-action 'none'"
    ),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
    "Cache-Control": "private, no-store",
}

_XML_SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "private, no-store",
}

_SVG_BADGE_HEADERS = {
    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "public, max-age=60, stale-while-revalidate=30",
}


def _get_portal_semaphore() -> asyncio.Semaphore:
    global _portal_sem
    if _portal_sem is None:
        _portal_sem = asyncio.Semaphore(8)
    return _portal_sem


def _extract_client_ip(request: web.Request) -> str:
    trust_proxy = os.getenv("TRUST_PROXY", "").strip().lower() in ("1", "true", "yes")
    client_ip = request.remote or "unknown"
    if trust_proxy:
        xff_parts = [
            p.strip()
            for p in request.headers.get("X-Forwarded-For", "").split(",")
            if p.strip()
        ]
        if xff_parts:
            # Rightmost IP is added by trusted reverse proxy
            client_ip = xff_parts[-1]
    return client_ip


def check_portal_ip_rate_limit(ip: str, *, limit: int = _PORTAL_RATE_LIMIT_PER_IP) -> bool:
    """Return True if IP is within rate limit, False if throttled."""
    now = time.monotonic()
    cutoff = now - _PORTAL_RATE_WINDOW_SEC
    q = _portal_ip_hits.get(ip)
    if q is None:
        if len(_portal_ip_hits) >= _PORTAL_RATE_MAX_IPS:
            _portal_ip_hits.popitem(last=False)
        q = deque()
        _portal_ip_hits[ip] = q
    else:
        _portal_ip_hits.move_to_end(ip)
    while q and q[0] < cutoff:
        q.popleft()
    if len(q) >= limit:
        return False
    q.append(now)
    return True


def _reset_rate_limiter_for_tests() -> None:
    _portal_ip_hits.clear()


def _enforce_rate_limit(request: web.Request) -> None:
    ip = _extract_client_ip(request)
    if not check_portal_ip_rate_limit(ip):
        raise web.HTTPTooManyRequests(
            text="Too Many Requests",
            headers={"Retry-After": "60"},
        )


def _html_response(body: str, status: int = 200) -> web.Response:
    return web.Response(
        text=body,
        status=status,
        content_type="text/html",
        charset="utf-8",
        headers=_HTML_SECURITY_HEADERS,
    )


# ── Route Handlers ────────────────────────────────────────────────────────────

async def _portal_board(request: web.Request) -> web.Response:
    """Feature 17: HMAC-Signed Ephemeral Web Kanban & Gantt Viewer."""
    _enforce_rate_limit(request)
    token = request.query.get("token", "").strip()
    try:
        payload = verify_ephemeral_token(token, "board")
    except PortalTokenError as exc:
        title = "Link Expired" if exc.reason == "expired" else "Unauthorized"
        return _html_response(render_error_html(title, exc.message, 401), status=401)

    exp_dt = datetime.fromtimestamp(payload.exp, tz=timezone.utc)
    default_view = str(payload.opts.get("view", "kanban"))
    try:
        async with _get_portal_semaphore():
            data = await build_board_data(
                payload.uid,
                guild_id=payload.gid,
                project_id=payload.pid,
                default_view=default_view,
                expires_at=exp_dt,
                is_guild_admin=bool(payload.opts.get("adm")),
            )
    except PermissionError as exc:
        return _html_response(render_error_html("Access Denied", str(exc), 403), status=403)
    except (ValueError, LookupError) as exc:
        return _html_response(render_error_html("Not Found", str(exc), 404), status=404)
    except Exception:
        log.exception("Portal board view rendering failed")
        return _html_response(
            render_error_html("Server Error", "Failed to load board view.", 500),
            status=500,
        )

    html_body = await asyncio.to_thread(render_board_html, data)
    return _html_response(html_body, status=200)


async def _portal_status(request: web.Request) -> web.Response:
    """Feature 18: Opt-in Read-Only Guild SLA & Project Health Status Page."""
    _enforce_rate_limit(request)
    token = request.match_info["token"]
    try:
        async with _get_portal_semaphore():
            rec = await resolve_rotatable_token(token, "status")
            if rec is None or rec.project_id is None:
                return _html_response(
                    render_error_html("Not Found", "Status page not found or token was revoked.", 404),
                    status=404,
                )
            data = await build_status_page_data(rec.project_id)
    except LookupError as exc:
        return _html_response(render_error_html("Not Found", str(exc), 404), status=404)
    except Exception:
        log.exception("Portal status page rendering failed")
        return _html_response(
            render_error_html("Server Error", "Failed to load status page.", 500),
            status=500,
        )

    html_body = await asyncio.to_thread(render_status_html, data)
    return _html_response(html_body, status=200)


async def _portal_graph(request: web.Request) -> web.Response:
    """Feature 19: HMAC-Signed Interactive SVG Mindmap & Dependency Explorer."""
    _enforce_rate_limit(request)
    token = request.query.get("token", "").strip()
    try:
        payload = verify_ephemeral_token(token, "graph")
    except PortalTokenError as exc:
        title = "Link Expired" if exc.reason == "expired" else "Unauthorized"
        return _html_response(render_error_html(title, exc.message, 401), status=401)

    if payload.pid is None:
        return _html_response(
            render_error_html("Bad Request", "Graph view requires a project scope.", 400),
            status=400,
        )

    exp_dt = datetime.fromtimestamp(payload.exp, tz=timezone.utc)
    try:
        async with _get_portal_semaphore():
            data = await build_graph_data(
                payload.uid,
                payload.pid,
                guild_id=payload.gid,
                expires_at=exp_dt,
                is_guild_admin=bool(payload.opts.get("adm")),
            )
    except PermissionError as exc:
        return _html_response(render_error_html("Access Denied", str(exc), 403), status=403)
    except (ValueError, LookupError) as exc:
        return _html_response(render_error_html("Not Found", str(exc), 404), status=404)
    except Exception:
        log.exception("Portal graph view rendering failed")
        return _html_response(
            render_error_html("Server Error", "Failed to render dependency graph.", 500),
            status=500,
        )

    html_body = await asyncio.to_thread(render_graph_html, data)
    return _html_response(html_body, status=200)


async def _portal_rss(request: web.Request) -> web.Response:
    """Feature 20: Authenticated Atom 1.0 / RSS 2.0 Activity & Deadline Feed."""
    _enforce_rate_limit(request)
    token = request.match_info["token"]
    fmt = request.query.get("format", "atom").strip().lower()
    if fmt not in ("atom", "rss"):
        fmt = "atom"

    try:
        async with _get_portal_semaphore():
            rec = await resolve_rotatable_token(token, "rss")
            if rec is None:
                raise web.HTTPNotFound()
            data = await build_feed_data(
                rec.user_id,
                project_id=rec.project_id,
                guild_id=getattr(rec, "guild_id", None),
                self_url=str(request.url),
            )
            xml_body, content_type = render_feed_xml(data, fmt=fmt)
    except web.HTTPException:
        raise
    except PermissionError as exc:
        return _html_response(render_error_html("Access Denied", str(exc), 403), status=403)
    except (ValueError, LookupError):
        raise web.HTTPNotFound()
    except Exception:
        log.exception("RSS/Atom feed generation failed")
        raise web.HTTPInternalServerError()

    return web.Response(
        text=xml_body,
        status=200,
        content_type=content_type,
        charset="utf-8",
        headers=_XML_SECURITY_HEADERS,
    )


async def _portal_invoice(request: web.Request) -> web.Response:
    """Feature 21: HMAC-Signed Client Timesheet & Invoice Web Print View."""
    _enforce_rate_limit(request)
    token = request.query.get("token", "").strip()
    try:
        payload = verify_ephemeral_token(token, "invoice")
    except PortalTokenError as exc:
        title = "Link Expired" if exc.reason == "expired" else "Unauthorized"
        return _html_response(render_error_html(title, exc.message, 401), status=401)

    if payload.pid is None:
        return _html_response(
            render_error_html("Bad Request", "Invoice view requires a project scope.", 400),
            status=400,
        )

    exp_dt = datetime.fromtimestamp(payload.exp, tz=timezone.utc)
    days = int(payload.opts.get("days", 30))
    billable_only = bool(payload.opts.get("billable_only", True))
    try:
        async with _get_portal_semaphore():
            data = await build_invoice_data(
                payload.uid,
                payload.pid,
                guild_id=payload.gid,
                days=days,
                billable_only=billable_only,
                expires_at=exp_dt,
                is_guild_admin=bool(payload.opts.get("adm")),
            )
    except PermissionError as exc:
        return _html_response(render_error_html("Access Denied", str(exc), 403), status=403)
    except (ValueError, LookupError) as exc:
        return _html_response(render_error_html("Not Found", str(exc), 404), status=404)
    except Exception:
        log.exception("Portal invoice rendering failed")
        return _html_response(
            render_error_html("Server Error", "Failed to build timesheet invoice.", 500),
            status=500,
        )

    html_body = await asyncio.to_thread(render_invoice_html, data)
    return _html_response(html_body, status=200)


async def _portal_badge(request: web.Request) -> web.Response:
    """Feature 22: Live Dynamic Pure Python SVG Status Badges."""
    _enforce_rate_limit(request)
    token = request.match_info["token"]
    metric = request.match_info["metric"].strip().lower()
    if metric not in VALID_BADGE_METRICS:
        raise web.HTTPBadRequest(text="Unsupported badge metric. Use: sprint, sla, tasks, health.")

    try:
        async with _get_portal_semaphore():
            rec = await resolve_rotatable_token(token, "badge")
            if rec is None or rec.project_id is None:
                raise web.HTTPNotFound()
            badge = await build_badge_metric(rec.project_id, metric)
            svg_body = render_badge_svg(badge)
    except web.HTTPException:
        raise
    except LookupError:
        raise web.HTTPNotFound()
    except ValueError as exc:
        raise web.HTTPBadRequest(text=str(exc))
    except Exception:
        log.exception("Portal SVG badge generation failed")
        raise web.HTTPInternalServerError()

    return web.Response(
        text=svg_body,
        status=200,
        content_type="image/svg+xml",
        charset="utf-8",
        headers=_SVG_BADGE_HEADERS,
    )


async def _portal_flow(request: web.Request) -> web.Response:
    """Feature 73 / 98C: HMAC-Signed Interactive HTML5 + Inline SVG NativeFlow Canvas."""
    _enforce_rate_limit(request)
    token = request.query.get("token", "").strip()
    try:
        payload = verify_ephemeral_token(token, "flow")
    except PortalTokenError as exc:
        status = 401 if exc.reason == "expired" else 403
        return _html_response(render_error_html("Invalid Flow Link", exc.message, status), status=status)

    wf_id = int(payload.opts.get("workflow_id") or 0)
    if wf_id <= 0:
        return _html_response(render_error_html("Missing Workflow ID", "Workflow ID missing in token.", 400), status=400)

    try:
        from native_flow import math_nodes, renderer as nf_renderer, store as nf_store
        async with _get_portal_semaphore():
            wf = await nf_store.get_workflow(wf_id)
            if not wf:
                return _html_response(render_error_html("Workflow Not Found", f"Workflow #{wf_id} was not found.", 404), status=404)
            is_adm = bool(payload.opts.get("adm"))
            if wf.guild_id is not None:
                if payload.gid != wf.guild_id or (wf.owner_id != payload.uid and not is_adm):
                    return _html_response(
                        render_error_html("Access Denied", "You do not have permission to view this workflow.", 403),
                        status=403,
                    )
            elif wf.owner_id != payload.uid:
                return _html_response(
                    render_error_html("Access Denied", "You do not have permission to view this workflow.", 403),
                    status=403,
                )
            runs = await nf_store.list_recent_runs(wf.workflow_id, limit=1)
            latest = runs[0] if runs else None
            tel = math_nodes.flow_telemetry.snapshot(wf.workflow_id)
            html_body = await asyncio.to_thread(
                nf_renderer.render_portal_flow_html, wf, latest_run=latest, telemetry=tel
            )
    except Exception:
        log.exception("Portal flow canvas render failed")
        return _html_response(render_error_html("Render Error", "Could not render workflow canvas.", 500), status=500)

    return _html_response(html_body, status=200)


# ── App Registration ──────────────────────────────────────────────────────────

def register_portal_routes(app: web.Application) -> None:
    """Mount all Pillar 4 & Pillar 13 Micro-Portal HTTP routes onto the aiohttp application."""
    app.router.add_get("/portal/board", _portal_board)
    app.router.add_get("/portal/status/{token}", _portal_status)
    app.router.add_get("/portal/graph", _portal_graph)
    app.router.add_get("/feed/{token}.xml", _portal_rss)
    app.router.add_get("/portal/invoice", _portal_invoice)
    app.router.add_get("/badge/{token}/{metric}.svg", _portal_badge)
    app.router.add_get("/portal/flow", _portal_flow)
