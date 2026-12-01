"""
monitoring/logger_setup.py — Structured multi-file logging setup.

Provides:
  - setup_logging()  : Call once at startup in main.py to replace the inline setup.
  - get_logger(name) : Per-module logger factory (thin wrapper).

Log files:
  logs/bot.log      — INFO and above  (rotating, 5 MB × 5 backups)
  logs/errors.log   — WARNING and above only (easy to grep for problems)
  logs/commands.log — Command audit trail written by CommandsLogger
"""
from __future__ import annotations

import logging
import logging.handlers
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LOG_DIR = ROOT / "logs"

# ── Formatters ──────────────────────────────────────────────────────────────

_STANDARD_FMT = logging.Formatter(
    "%(asctime)s | %(levelname)-8s | %(name)-30s — %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)

_ERROR_FMT = logging.Formatter(
    "%(asctime)s | %(levelname)-8s | %(name)-30s — %(message)s\n"
    "  guild=%(guild_id)s  user=%(user_id)s  cmd=%(command)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)

# ── Filters ─────────────────────────────────────────────────────────────────

class _ErrorOnlyFilter(logging.Filter):
    """Pass only WARNING and above — keeps errors.log lean."""
    def filter(self, record: logging.LogRecord) -> bool:
        return record.levelno >= logging.WARNING


class ContextInjectFilter(logging.Filter):
    """
    Inject optional context fields so _ERROR_FMT never raises KeyError.
    Call log.warning(..., extra={"guild_id": ..., "user_id": ..., "command": ...})
    to populate these fields; they default to '-' when absent.
    """
    def filter(self, record: logging.LogRecord) -> bool:
        record.guild_id  = getattr(record, "guild_id",  "-")
        record.user_id   = getattr(record, "user_id",   "-")
        record.command   = getattr(record, "command",   "-")
        return True


# ── Public API ───────────────────────────────────────────────────────────────

class _DropOnFullQueueHandler(logging.handlers.QueueHandler):
    """Non-blocking QueueHandler that drops records instead of blocking/OOMing if disk stalls."""
    def enqueue(self, record: logging.LogRecord) -> None:
        try:
            self.queue.put_nowait(record)
        except Exception:
            pass


_log_listener: logging.handlers.QueueListener | None = None
_log_child_handlers: list[logging.Handler] = []


def stop_logging() -> None:
    """Stop the background QueueListener and close child file handlers cleanly."""
    global _log_listener, _log_child_handlers
    if _log_listener is not None:
        try:
            _log_listener.stop()
        except Exception:
            pass
        _log_listener = None
    for h in _log_child_handlers:
        try:
            h.close()
        except Exception:
            pass
    _log_child_handlers = []


def setup_logging(level: int = logging.INFO) -> None:
    """
    Configure the root logger with non-blocking QueueHandler -> QueueListener
    so rotating file disk I/O never stalls the asyncio event loop.
    """
    global _log_listener, _log_child_handlers
    import queue

    stop_logging()
    LOG_DIR.mkdir(exist_ok=True)

    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

    context_filter = ContextInjectFilter()
    error_filter   = _ErrorOnlyFilter()

    # ── bot.log — general INFO+ ──────────────────────────────────────────────
    bot_handler = logging.handlers.RotatingFileHandler(
        LOG_DIR / "bot.log",
        maxBytes=5_242_880,   # 5 MB
        backupCount=5,
        encoding="utf-8",
    )
    bot_handler.setFormatter(_STANDARD_FMT)
    bot_handler.addFilter(context_filter)

    # ── errors.log — WARNING+ with context ──────────────────────────────────
    error_handler = logging.handlers.RotatingFileHandler(
        LOG_DIR / "errors.log",
        maxBytes=2_097_152,   # 2 MB
        backupCount=10,
        encoding="utf-8",
    )
    error_handler.setFormatter(_ERROR_FMT)
    error_handler.addFilter(context_filter)
    error_handler.addFilter(error_filter)

    # ── console — INFO+ ──────────────────────────────────────────────────────
    console_handler = logging.StreamHandler(sys.stdout)
    console_handler.setFormatter(_STANDARD_FMT)
    console_handler.addFilter(context_filter)

    log_queue: queue.Queue = queue.Queue(maxsize=10_000)
    queue_handler = _DropOnFullQueueHandler(log_queue)
    queue_handler.addFilter(context_filter)
    _log_child_handlers = [bot_handler, error_handler]
    _log_listener = logging.handlers.QueueListener(
        log_queue, bot_handler, error_handler, console_handler, respect_handler_level=True
    )
    _log_listener.start()

    logging.basicConfig(
        level=level,
        handlers=[queue_handler],
        force=True,   # override any previous basicConfig call
    )

    # Suppress noisy third-party loggers
    for _name in ("discord", "discord.http", "discord.gateway", "aiohttp.access"):
        logging.getLogger(_name).setLevel(logging.WARNING)

    logging.getLogger("monitoring").info("Logging system initialised — logs dir: %s", LOG_DIR)


def get_logger(name: str) -> logging.Logger:
    """Thin convenience wrapper — mirrors logging.getLogger."""
    return logging.getLogger(name)
