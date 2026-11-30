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
import logging
import time
from typing import Optional

import sys

from aiohttp import web

from core.config import config

log = logging.getLogger(__name__)

_start_time = time.monotonic()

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
            await conn.fetchval("SELECT 1")
        return web.json_response({"ready": True}, status=200)
    except Exception as exc:
        log.warning("Readiness probe failed: %s", exc)
        return web.json_response({"ready": False, "error": "Database unavailable"}, status=503)


async def _metrics(request: web.Request) -> web.Response:
    """Expose internal metrics: DB pool, caches, BulkWriter."""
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

    token = request.match_info["token"]
    try:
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
    app = web.Application()
    app.router.add_get("/",       _index)
    app.router.add_get("/health", _health)
    app.router.add_get("/ready",  _ready)
    app.router.add_get("/metrics", _metrics)
    app.router.add_get("/calendar/{token}.ics", _calendar_feed)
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
        "Async webserver started on %s:%d (endpoints: / /health /ready /metrics /calendar/{token}.ics)",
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
