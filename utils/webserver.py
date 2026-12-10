"""
utils/webserver.py — High-performance async keep-alive server v2
Changes over v1 (Flask):
  - Replaced synchronous Flask/WSGI with aiohttp (pure async, same event loop)
  - No dedicated daemon thread needed — runs as a coroutine on the bot's loop
  - Supports concurrent HTTP connections without blocking the bot
  - Added /metrics endpoint exposing DB pool, cache, and BulkWriter stats
  - Added /ready endpoint for liveness probes (Render, Railway, fly.io)
"""
from __future__ import annotations

import asyncio
from collections import OrderedDict, deque
import hmac
import logging
import os
import time
from typing import Optional

import sys

from aiohttp import web

from core.config import config

log = logging.getLogger(__name__)

_start_time = time.monotonic()

# Per-IP sliding-window rate limiter + concurrency guard for /calendar/{token}.ics
_CAL_RATE_WINDOW_SEC = 60.0
_CAL_RATE_LIMIT_PER_IP = 30
_CAL_RATE_MAX_IPS = 4096
_cal_ip_hits: OrderedDict[str, deque[float]] = OrderedDict()
_cal_sem: Optional[asyncio.Semaphore] = None


def _get_cal_semaphore() -> asyncio.Semaphore:
    global _cal_sem
    if _cal_sem is None:
        _cal_sem = asyncio.Semaphore(4)
    return _cal_sem


def _check_calendar_ip_rate_limit(ip: str) -> bool:
    """Return True if the IP is allowed, False if rate-limited."""
    now = time.monotonic()
    cutoff = now - _CAL_RATE_WINDOW_SEC
    q = _cal_ip_hits.get(ip)
    if q is None:
        if len(_cal_ip_hits) >= _CAL_RATE_MAX_IPS:
            _cal_ip_hits.popitem(last=False)
        q = deque()
        _cal_ip_hits[ip] = q
    else:
        _cal_ip_hits.move_to_end(ip)
    while q and q[0] < cutoff:
        q.popleft()
    if len(q) >= _CAL_RATE_LIMIT_PER_IP:
        return False
    q.append(now)
    return True

# ─────────────────────────────────────────────────────────────────────────────
# Route handlers
# ─────────────────────────────────────────────────────────────────────────────

async def _index(request: web.Request) -> web.Response:
    return web.json_response({
        "status":  "online",
        "service": "To-Do List Bot Gen 2",
        "uptime_s": round(time.monotonic() - _start_time, 1),
    })


async def _health(request: web.Request) -> web.Response:
    return web.json_response({"status": "ok"}, status=200)


async def _ready(request: web.Request) -> web.Response:
    """Kubernetes/Render readiness probe — returns 200 only when DB is reachable."""
    try:
        from core.database import db
        if db._pool is None:
            return web.json_response({"ready": False, "error": "Database pool not initialized"}, status=503)
        async with db.acquire(timeout=3.0) as conn:
            await conn.fetchval("SELECT 1", timeout=3.0)
        return web.json_response({"ready": True}, status=200)
    except Exception as exc:
        log.warning("Readiness probe failed: %s", exc)
        return web.json_response({"ready": False, "error": "Database unavailable"}, status=503)


async def _metrics(request: web.Request) -> web.Response:
    """Expose internal metrics: DB pool, caches, BulkWriter (fail-closed unless token set or loopback)."""
    expected_token = os.getenv("METRICS_AUTH_TOKEN", "").strip()
    if expected_token:
        auth_header = request.headers.get("Authorization", "")
        provided = auth_header[7:].strip() if auth_header.startswith("Bearer ") else ""
        if not provided or not hmac.compare_digest(provided, expected_token):
            return web.json_response({"error": "Unauthorized"}, status=401)
    elif (
        request.remote not in ("127.0.0.1", "::1", "localhost")
        or request.headers.get("X-Forwarded-For")
        or request.headers.get("Forwarded")
    ):
        return web.json_response({"error": "Metrics auth token required"}, status=403)
    try:
        from core.database import db
        return web.json_response({
            "uptime_s": round(time.monotonic() - _start_time, 1),
            "database": db.metrics,
        })
    except Exception as exc:
        log.warning("Metrics endpoint failed: %s", exc)
        return web.json_response({"error": "Metrics unavailable"}, status=500)


async def _calendar_feed(request: web.Request) -> web.Response:
    from calendar_feed.service import build_calendar_feed

    trust_proxy = os.getenv("TRUST_PROXY", "").strip().lower() in ("1", "true", "yes")
    client_ip = request.remote or "unknown"
    if trust_proxy:
        xff_parts = [p.strip() for p in request.headers.get("X-Forwarded-For", "").split(",") if p.strip()]
        if xff_parts:
            # Rightmost entry is appended by the trusted reverse proxy (leftmost is spoofable by client)
            client_ip = xff_parts[-1]
    if not _check_calendar_ip_rate_limit(client_ip):
        raise web.HTTPTooManyRequests(headers={"Retry-After": "60"})

    token = request.match_info["token"]
    sem = _get_cal_semaphore()
    try:
        async with sem:
            ical = await build_calendar_feed(token)
    except LookupError:
        raise web.HTTPNotFound()
    except Exception:
        log.exception("Calendar feed generation failed")
        raise web.HTTPInternalServerError()
    return web.Response(
        text=ical,
        content_type="text/calendar",
        charset="utf-8",
        headers={"Cache-Control": "private, no-store"},
    )


# ─────────────────────────────────────────────────────────────────────────────
# App factory & start
# ─────────────────────────────────────────────────────────────────────────────

def _build_app() -> web.Application:
    from portal.routes import register_portal_routes

    app = web.Application()
    app.router.add_get("/",       _index)
    app.router.add_get("/health", _health)
    app.router.add_get("/ready",  _ready)
    app.router.add_get("/metrics", _metrics)
    app.router.add_get("/calendar/{token}.ics", _calendar_feed)
    register_portal_routes(app)
    return app


async def start_async() -> Optional[web.AppRunner]:
    """
    Start the aiohttp server as a coroutine on the existing event loop.
    Call this from setup_hook or on_ready — never before the loop is running.
    Returns the AppRunner so the caller can keep a reference for graceful shutdown.
    """
    if not config.webserver.enabled:
        log.info("Webserver disabled — skipping")
        return None

    app    = _build_app()
    runner = web.AppRunner(app, access_log=None)  # suppress per-request logs
    await runner.setup()
    site = web.TCPSite(
        runner,
        config.webserver.host,
        config.webserver.port,
        reuse_address=True,
        reuse_port=(sys.platform != "win32"),  # not supported on Windows
    )
    await site.start()
    log.info(
        "Async webserver started on %s:%d (endpoints: / /health /ready /metrics /calendar/{token}.ics /portal/* /feed/{token}.xml /badge/{token}/{metric}.svg)",
        config.webserver.host,
        config.webserver.port,
    )
    return runner


def start() -> None:
    """
    Backward-compatible synchronous shim.
    Schedules start_async() on the running event loop.
    Called from main.py before bot.start().
    """
    try:
        loop = asyncio.get_event_loop()
        loop.create_task(start_async(), name="webserver")
    except RuntimeError:
        # If no loop is running yet, fall back to scheduling via ensure_future
        asyncio.ensure_future(start_async())
