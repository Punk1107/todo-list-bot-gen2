"""
core/feature_flags.py — Per-Guild Modular Feature Flags Engine (Gen 6.0 Feature 66).

Allows server administrators to independently enable or disable optional domain modules
per Discord guild (e.g. disabling RPG/Duels/Shop in a corporate server, or disabling
Agile/ADR in a personal study server), while core task & admin commands stay protected.

Backed by `guild_module_flags` table + 60-second per-guild in-memory TTL cache.
"""
from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
import logging
import time
from typing import Optional

from core.database import db

log = logging.getLogger(__name__)

_CACHE_TTL_SEC = 60.0
_FLAGS_CACHE_MAX = 2048


@dataclass(frozen=True)
class ModuleDef:
    key: str
    emoji: str
    label_en: str
    label_th: str
    commands: frozenset[str]


GUILD_MODULES: tuple[ModuleDef, ...] = (
    ModuleDef(
        key="gamification",
        emoji="⚔️",
        label_en="Gamification, RPG, Shop, Quests & Duels",
        label_th="เกมมิฟิเคชัน RPG ร้านค้า เควส และดวล",
        commands=frozenset({"streak", "rpg", "shop", "bounty", "league", "duel", "quest", "kudos", "leaderboard", "habits"}),
    ),
    ModuleDef(
        key="agile",
        emoji="🏃",
        label_en="Agile, Sprints, Epics, Roadmaps & Standups",
        label_th="Agile, Sprint, Epic, Roadmap และ Standup",
        commands=frozenset({"sprint", "epic", "poker", "roadmap", "standup", "changelog"}),
    ),
    ModuleDef(
        key="knowledge",
        emoji="📚",
        label_en="Wiki Knowledge Base & ADRs",
        label_th="วิกิเอกสาร (Wiki) และบันทึก ADR",
        commands=frozenset({"doc", "decision"}),
    ),
    ModuleDef(
        key="study",
        emoji="🧠",
        label_en="Spaced Repetition Study Flashcards",
        label_th="บัตรคำช่วยจำ Spaced Repetition (/study)",
        commands=frozenset({"study"}),
    ),
    ModuleDef(
        key="focus",
        emoji="🍅",
        label_en="Pomodoro Focus, Soundscapes, Time & Day Planner",
        label_th="โฟกัส Pomodoro เสียงสมาธิ จับเวลา และแผนรายวัน",
        commands=frozenset({"focus", "time", "workload", "dayplan"}),
    ),
    ModuleDef(
        key="goals",
        emoji="🎯",
        label_en="Multi-Tier OKRs & Habit Tracker 2.0",
        label_th="เป้าหมาย OKRs และติดตามนิสัย (/goal, /habit)",
        commands=frozenset({"goal", "habit"}),
    ),
    ModuleDef(
        key="analytics",
        emoji="📈",
        label_en="Analytics, Forecasting, Math Optimizer & Web Portal",
        label_th="สถิติวิเคราะห์ พยากรณ์ คณิตศาสตร์ (/optimize) และ Web Portal",
        commands=frozenset({"analytics", "forecast", "portal", "optimize"}),
    ),
    ModuleDef(
        key="automation",
        emoji="⚡",
        label_en="ECA Automations, Cron, SLA, Blueprints & NativeFlow",
        label_th="ระบบอัตโนมัติ ECA, Cron, SLA, Blueprint และ NativeFlow",
        commands=frozenset({"automation", "sla", "blueprint", "flow"}),
    ),
)

MODULE_BY_KEY: dict[str, ModuleDef] = {m.key: m for m in GUILD_MODULES}
_COMMAND_TO_MODULE: dict[str, str] = {
    cmd: m.key for m in GUILD_MODULES for cmd in m.commands
}

# Core commands can never be disabled so admins cannot lock themselves out
CORE_PROTECTED_COMMANDS: frozenset[str] = frozenset(
    {"add", "task", "done", "delete", "help", "settings", "admin", "monitoring", "privacy", "trash", "restore"}
)

# guild_id -> (expires_monotonic, {module_key: bool})
_FLAGS_CACHE: OrderedDict[str, tuple[float, dict[str, bool]]] = OrderedDict()


def invalidate_guild_flags_cache(guild_id: str) -> None:
    _FLAGS_CACHE.pop(str(guild_id), None)


def clear_all_flags_cache() -> None:
    _FLAGS_CACHE.clear()


def purge_expired_flags_cache() -> int:
    """Remove expired entries from `_FLAGS_CACHE` and return how many were purged."""
    now = time.monotonic()
    expired = [gid for gid, (exp, _) in list(_FLAGS_CACHE.items()) if now >= exp]
    for gid in expired:
        _FLAGS_CACHE.pop(gid, None)
    return len(expired)


def resolve_module_for_command(root_command_name: str) -> Optional[str]:
    """Return the toggleable module key for a root slash command, or None if core/unmapped."""
    name = (root_command_name or "").strip().lower().split(" ", 1)[0]
    if not name or name in CORE_PROTECTED_COMMANDS:
        return None
    return _COMMAND_TO_MODULE.get(name)


async def get_guild_module_flags(guild_id: str) -> dict[str, bool]:
    """Return `{module_key: is_enabled}` for all 8 modules in `guild_id` (default True)."""
    gid = str(guild_id)
    now = time.monotonic()
    cached = _FLAGS_CACHE.get(gid)
    if cached is not None:
        if now < cached[0]:
            _FLAGS_CACHE.move_to_end(gid)
            return dict(cached[1])
        _FLAGS_CACHE.pop(gid, None)

    flags = {m.key: True for m in GUILD_MODULES}
    can_query = getattr(db, "_pool", None) is not None or hasattr(db.afetchall, "assert_called")
    if can_query:
        try:
            rows = await db.afetchall(
                "SELECT module_key, is_enabled FROM guild_module_flags WHERE guild_id = $1",
                (gid,),
            )
            for r in (rows or []):
                mk = str(r.get("module_key") or "")
                if mk in MODULE_BY_KEY:
                    flags[mk] = bool(r.get("is_enabled", True))
        except Exception as exc:
            log.debug("Failed loading guild_module_flags for %s: %s", gid, exc)

    if gid in _FLAGS_CACHE:
        _FLAGS_CACHE.move_to_end(gid)
    elif len(_FLAGS_CACHE) >= _FLAGS_CACHE_MAX:
        _FLAGS_CACHE.popitem(last=False)
    _FLAGS_CACHE[gid] = (now + _CACHE_TTL_SEC, flags)
    return dict(flags)


async def set_guild_module_flag(
    guild_id: str,
    module_key: str,
    enabled: bool,
    actor_id: str,
) -> dict[str, bool]:
    """Enable or disable a module for a specific Discord guild."""
    mk = (module_key or "").strip().lower()
    if mk not in MODULE_BY_KEY:
        raise ValueError(f"Unknown module '{module_key}'. Valid: {', '.join(MODULE_BY_KEY)}")
    gid = str(guild_id)
    await db.aexecute(
        """INSERT INTO guild_module_flags (guild_id, module_key, is_enabled, updated_by, updated_at)
           VALUES ($1, $2, $3, $4, NOW())
           ON CONFLICT (guild_id, module_key) DO UPDATE
             SET is_enabled = EXCLUDED.is_enabled,
                 updated_by = EXCLUDED.updated_by,
                 updated_at = NOW()""",
        (gid, mk, bool(enabled), str(actor_id)),
    )
    db.query_cache.invalidate_table("guild_module_flags")
    invalidate_guild_flags_cache(gid)
    await db.alog_action(
        str(actor_id),
        "module_flag_updated",
        gid,
        f"{mk}={'enabled' if enabled else 'disabled'}",
    )
    return await get_guild_module_flags(gid)


async def is_command_enabled_for_guild(
    guild_id: Optional[str],
    root_command_name: str,
) -> tuple[bool, Optional[str]]:
    """
    Check if `root_command_name` is allowed in `guild_id`.
    Returns `(True, None)` for DMs, core commands, or enabled modules;
    returns `(False, module_key)` when disabled by server admin.
    """
    if not guild_id:
        return True, None
    mod_key = resolve_module_for_command(root_command_name)
    if mod_key is None:
        return True, None
    flags = await get_guild_module_flags(str(guild_id))
    if not flags.get(mod_key, True):
        return False, mod_key
    return True, None
