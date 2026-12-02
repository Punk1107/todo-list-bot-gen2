"""
security_rls/client.py — RLS-enforced Database Client Adapter

Executes database operations wrapped in the appropriate user context, ensuring
that PostgreSQL Row Level Security (RLS) denies unauthorised access at the engine level.
"""
from __future__ import annotations

import logging
from typing import Any, List, Optional, Sequence

from security_rls.context import scoped_user_context

log = logging.getLogger(__name__)


class RLSClient:
    """
    Executes database operations with user-scoped RLS context.

    Can be used alongside or wrapped around core.database.db without
    altering existing codebase interfaces.
    """

    def __init__(self, db_manager: Any) -> None:
        self._db = db_manager

    def _invalidate_for_sql(self, sql: str) -> None:
        qcache = getattr(self._db, "query_cache", None)
        if qcache is None:
            return
        from core.database import _detect_tables
        tables = _detect_tables(sql)
        if tables:
            qcache.invalidate_tables(list(tables))
        else:
            qcache.invalidate_all()

    async def execute_as_user(
        self,
        user_id: str,
        sql: str,
        *args: Any,
    ) -> str:
        """Execute a write statement (INSERT/UPDATE/DELETE) under user_id RLS context."""
        async with self._db.acquire() as conn:
            async with conn.transaction():
                async with scoped_user_context(conn, user_id):
                    res = await conn.execute(sql, *args)
        self._invalidate_for_sql(sql)
        return res

    async def fetchone_as_user(
        self,
        user_id: str,
        sql: str,
        *args: Any,
    ) -> Optional[dict[str, Any]]:
        """Fetch a single row under user_id RLS context."""
        async with self._db.acquire() as conn:
            async with conn.transaction():
                async with scoped_user_context(conn, user_id):
                    record = await conn.fetchrow(sql, *args)
        from core.database import _is_write_sql
        if _is_write_sql(sql):
            self._invalidate_for_sql(sql)
        return dict(record) if record else None

    async def fetchall_as_user(
        self,
        user_id: str,
        sql: str,
        *args: Any,
    ) -> list[dict[str, Any]]:
        """Fetch multiple rows under user_id RLS context."""
        async with self._db.acquire() as conn:
            async with conn.transaction():
                async with scoped_user_context(conn, user_id):
                    records = await conn.fetch(sql, *args)
        from core.database import _is_write_sql
        if _is_write_sql(sql):
            self._invalidate_for_sql(sql)
        return [dict(r) for r in records]

    async def fetch_accessible_tasks(
        self,
        user_id: str,
        project_id: Optional[int] = None,
        limit: int = 500,
    ) -> list[dict[str, Any]]:
        """
        Fetch active tasks visible to user_id (bounded).
        Thanks to RLS, 'SELECT ... FROM tasks' returns ONLY tasks the user is permitted to see!
        """
        safe_limit = max(1, min(int(limit), 1000))
        if project_id is not None:
            sql = (
                "SELECT task_id, task, status, priority, deadline, owner_id, guild_id, project_id, is_private, created_at, updated_at "
                "FROM tasks WHERE project_id = $1 AND is_deleted = FALSE ORDER BY task_id DESC LIMIT $2"
            )
            return await self.fetchall_as_user(user_id, sql, project_id, safe_limit)
        else:
            sql = (
                "SELECT task_id, task, status, priority, deadline, owner_id, guild_id, project_id, is_private, created_at, updated_at "
                "FROM tasks WHERE is_deleted = FALSE ORDER BY task_id DESC LIMIT $1"
            )
            return await self.fetchall_as_user(user_id, sql, safe_limit)
