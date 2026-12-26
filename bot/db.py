"""Lightweight async SQLite storage for access control, settings, and ephemeral link tokens."""

from __future__ import annotations

import asyncio
import secrets
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import aiosqlite


@dataclass(frozen=True, slots=True)
class AllowedUser:
    user_id: int
    username: str | None
    full_name: str | None
    added_at: str
    added_by: int | None


@dataclass(frozen=True, slots=True)
class LinkToken:
    token: str
    user_id: int
    url: str
    trim_start: float | None
    trim_end: float | None
    created_at: int


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS allowed_users (
    user_id INTEGER PRIMARY KEY,
    username TEXT,
    full_name TEXT,
    added_at TEXT NOT NULL,
    added_by INTEGER
);

CREATE TABLE IF NOT EXISTS access_requests (
    user_id INTEGER PRIMARY KEY,
    username TEXT,
    full_name TEXT,
    status TEXT NOT NULL,
    requested_at INTEGER NOT NULL,
    decided_at INTEGER
);

CREATE TABLE IF NOT EXISTS link_tokens (
    token TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL,
    url TEXT NOT NULL,
    trim_start REAL,
    trim_end REAL,
    created_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS bot_settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_link_tokens_created_at ON link_tokens(created_at);
"""


def _now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


class BotDatabase:
    def __init__(self, db_path: Path) -> None:
        self._db_path = db_path
        self._conn: aiosqlite.Connection | None = None
        self._write_lock = asyncio.Lock()

    async def init(self) -> None:
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = await aiosqlite.connect(self._db_path)
        conn.row_factory = aiosqlite.Row
        await conn.execute("PRAGMA journal_mode=WAL;")
        await conn.execute("PRAGMA busy_timeout=5000;")
        await conn.executescript(SCHEMA_SQL)
        await conn.commit()
        self._conn = conn

    async def close(self) -> None:
        if self._conn is not None:
            await self._conn.close()
            self._conn = None

    @property
    def _db(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("BotDatabase.init() must be called before use")
        return self._conn

    async def get_setting(self, key: str) -> str | None:
        async with self._db.execute(
            "SELECT value FROM bot_settings WHERE key = ?", (key,)
        ) as cur:
            row = await cur.fetchone()
        return str(row["value"]) if row is not None else None

    async def set_setting(self, key: str, value: str) -> None:
        async with self._write_lock:
            await self._db.execute(
                """
                INSERT INTO bot_settings (key, value) VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (key, value),
            )
            await self._db.commit()

    async def delete_setting(self, key: str) -> None:
        async with self._write_lock:
            await self._db.execute("DELETE FROM bot_settings WHERE key = ?", (key,))
            await self._db.commit()

    async def ensure_initial_users(
        self,
        owner_id: int,
        allowed_ids: tuple[int, ...] = (),
    ) -> None:
        now = _now_iso()
        async with self._write_lock:
            # Always ensure owner is present
            await self._db.execute(
                """
                INSERT INTO allowed_users (user_id, username, full_name, added_at, added_by)
                VALUES (?, NULL, NULL, ?, ?)
                ON CONFLICT(user_id) DO NOTHING
                """,
                (owner_id, now, owner_id),
            )

            # Seed ALLOWED_USER_IDS from env only once so explicit /revoke persists across restarts
            async with self._db.execute(
                "SELECT value FROM bot_settings WHERE key = 'initial_allowed_seeded'"
            ) as cur:
                seeded = (await cur.fetchone()) is not None

            if not seeded:
                for uid in allowed_ids:
                    if uid == owner_id:
                        continue
                    await self._db.execute(
                        """
                        INSERT INTO allowed_users (user_id, username, full_name, added_at, added_by)
                        VALUES (?, NULL, NULL, ?, ?)
                        ON CONFLICT(user_id) DO NOTHING
                        """,
                        (uid, now, owner_id),
                    )
                await self._db.execute(
                    """
                    INSERT INTO bot_settings (key, value) VALUES ('initial_allowed_seeded', '1')
                    ON CONFLICT(key) DO UPDATE SET value = '1'
                    """
                )
            await self._db.commit()

    async def is_allowed(self, user_id: int) -> bool:
        async with self._db.execute(
            "SELECT 1 FROM allowed_users WHERE user_id = ?", (user_id,)
        ) as cur:
            return (await cur.fetchone()) is not None

    async def allow_user(
        self,
        user_id: int,
        username: str | None = None,
        full_name: str | None = None,
        added_by: int | None = None,
    ) -> None:
        now = _now_iso()
        now_ts = int(time.time())
        async with self._write_lock:
            await self._db.execute(
                """
                INSERT INTO allowed_users (user_id, username, full_name, added_at, added_by)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET
                    username = COALESCE(excluded.username, allowed_users.username),
                    full_name = COALESCE(excluded.full_name, allowed_users.full_name)
                """,
                (user_id, username, full_name, now, added_by),
            )
            await self._db.execute(
                """
                UPDATE access_requests
                SET status = 'approved', decided_at = ?
                WHERE user_id = ?
                """,
                (now_ts, user_id),
            )
            await self._db.commit()

    async def revoke_user(self, user_id: int) -> bool:
        async with self._write_lock:
            cur = await self._db.execute(
                "DELETE FROM allowed_users WHERE user_id = ?", (user_id,)
            )
            await self._db.commit()
            return cur.rowcount > 0

    async def list_allowed_users(self) -> list[AllowedUser]:
        async with self._db.execute(
            """
            SELECT user_id, username, full_name, added_at, added_by
            FROM allowed_users
            ORDER BY added_at ASC, user_id ASC
            """
        ) as cur:
            rows = await cur.fetchall()
        return [
            AllowedUser(
                user_id=int(row["user_id"]),
                username=row["username"],
                full_name=row["full_name"],
                added_at=str(row["added_at"]),
                added_by=row["added_by"],
            )
            for row in rows
        ]

    async def create_or_get_request(
        self,
        user_id: int,
        username: str | None,
        full_name: str | None,
        cooldown_sec: int = 86400,
    ) -> tuple[str, bool]:
        """Record an access request. Returns (status, should_notify_owner)."""
        now_ts = int(time.time())
        async with self._write_lock:
            async with self._db.execute(
                "SELECT status, requested_at FROM access_requests WHERE user_id = ?",
                (user_id,),
            ) as cur:
                existing = await cur.fetchone()

            if existing is not None:
                status = str(existing["status"])
                requested_at = int(existing["requested_at"])
                if status == "rejected":
                    return "rejected", False
                if status == "pending" and (now_ts - requested_at) < cooldown_sec:
                    return "pending", False

            await self._db.execute(
                """
                INSERT INTO access_requests (
                    user_id, username, full_name, status, requested_at, decided_at
                )
                VALUES (?, ?, ?, 'pending', ?, NULL)
                ON CONFLICT(user_id) DO UPDATE SET
                    username = excluded.username,
                    full_name = excluded.full_name,
                    status = 'pending',
                    requested_at = excluded.requested_at,
                    decided_at = NULL
                """,
                (user_id, username, full_name, now_ts),
            )
            await self._db.commit()
            return "pending", True

    async def decide_request(
        self,
        user_id: int,
        approve: bool,
        added_by: int,
    ) -> tuple[bool, str | None, str | None]:
        """Atomically approve or reject a pending request."""
        now_iso = _now_iso()
        now_ts = int(time.time())
        new_status = "approved" if approve else "rejected"
        async with self._write_lock:
            async with self._db.execute(
                "SELECT username, full_name, status FROM access_requests WHERE user_id = ?",
                (user_id,),
            ) as cur:
                row = await cur.fetchone()
            if row is None or str(row["status"]) != "pending":
                return False, None, None

            username = row["username"]
            full_name = row["full_name"]
            cur = await self._db.execute(
                """
                UPDATE access_requests
                SET status = ?, decided_at = ?
                WHERE user_id = ? AND status = 'pending'
                """,
                (new_status, now_ts, user_id),
            )
            if cur.rowcount == 0:
                await self._db.commit()
                return False, None, None

            if approve:
                await self._db.execute(
                    """
                    INSERT INTO allowed_users (user_id, username, full_name, added_at, added_by)
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(user_id) DO UPDATE SET
                        username = COALESCE(excluded.username, allowed_users.username),
                        full_name = COALESCE(excluded.full_name, allowed_users.full_name)
                    """,
                    (user_id, username, full_name, now_iso, added_by),
                )
            await self._db.commit()
            return True, username, full_name

    async def set_request_status(self, user_id: int, status: str) -> None:
        now_ts = int(time.time())
        async with self._write_lock:
            await self._db.execute(
                """
                UPDATE access_requests
                SET status = ?, decided_at = ?
                WHERE user_id = ?
                """,
                (status, now_ts, user_id),
            )
            await self._db.commit()

    async def get_request_profile(self, user_id: int) -> tuple[str | None, str | None]:
        async with self._db.execute(
            "SELECT username, full_name FROM access_requests WHERE user_id = ?",
            (user_id,),
        ) as cur:
            row = await cur.fetchone()
        if row is None:
            return None, None
        return row["username"], row["full_name"]

    async def create_link_token(
        self,
        user_id: int,
        url: str,
        trim_start: float | None = None,
        trim_end: float | None = None,
    ) -> str:
        token = secrets.token_hex(4)
        now_ts = int(time.time())
        async with self._write_lock:
            await self._db.execute(
                """
                INSERT INTO link_tokens (token, user_id, url, trim_start, trim_end, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (token, user_id, url, trim_start, trim_end, now_ts),
            )
            await self._db.commit()
        return token

    async def get_link_token(self, token: str, ttl_hours: int) -> LinkToken | None:
        cutoff = int(time.time()) - ttl_hours * 3600
        async with self._db.execute(
            """
            SELECT token, user_id, url, trim_start, trim_end, created_at
            FROM link_tokens
            WHERE token = ? AND created_at >= ?
            """,
            (token, cutoff),
        ) as cur:
            row = await cur.fetchone()
        if row is None:
            return None
        return LinkToken(
            token=str(row["token"]),
            user_id=int(row["user_id"]),
            url=str(row["url"]),
            trim_start=row["trim_start"],
            trim_end=row["trim_end"],
            created_at=int(row["created_at"]),
        )

    async def prune_expired_tokens(self, ttl_hours: int) -> int:
        cutoff = int(time.time()) - ttl_hours * 3600
        async with self._write_lock:
            cur = await self._db.execute(
                "DELETE FROM link_tokens WHERE created_at < ?", (cutoff,)
            )
            await self._db.commit()
            return cur.rowcount
