"""Tests for bot.db async SQLite store."""

from __future__ import annotations

from pathlib import Path

from bot.db import BotDatabase


async def test_db_users_and_requests(tmp_path: Path) -> None:
    db = BotDatabase(tmp_path / "bot.db")
    await db.init()
    try:
        await db.ensure_initial_users(owner_id=100, allowed_ids=(200,))
        assert await db.is_allowed(100) is True
        assert await db.is_allowed(200) is True
        assert await db.is_allowed(300) is False

        # First request notifies owner
        status, notify = await db.create_or_get_request(300, "friend", "Ivan")
        assert status == "pending"
        assert notify is True

        # Repeated request inside cooldown does not spam owner
        status2, notify2 = await db.create_or_get_request(300, "friend", "Ivan")
        assert status2 == "pending"
        assert notify2 is False

        # Approve user
        await db.allow_user(300, username="friend", full_name="Ivan", added_by=100)
        assert await db.is_allowed(300) is True

        users = await db.list_allowed_users()
        assert {u.user_id for u in users} == {100, 200, 300}

        # Revoke user
        assert await db.revoke_user(300) is True
        assert await db.is_allowed(300) is False
        assert await db.revoke_user(300) is False

        # Reject flow
        await db.create_or_get_request(400, "stranger", "Bob")
        await db.set_request_status(400, "rejected")
        status_r, notify_r = await db.create_or_get_request(400, "stranger", "Bob")
        assert status_r == "rejected"
        assert notify_r is False
    finally:
        await db.close()


async def test_db_link_tokens(tmp_path: Path) -> None:
    db = BotDatabase(tmp_path / "bot.db")
    await db.init()
    try:
        token = await db.create_link_token(100, "https://youtu.be/abc", 3.0, 10.0)
        assert len(token) == 8

        rec = await db.get_link_token(token, ttl_hours=24)
        assert rec is not None
        assert rec.user_id == 100
        assert rec.url == "https://youtu.be/abc"
        assert rec.trim_start == 3.0
        assert rec.trim_end == 10.0

        # Expired when ttl=0
        assert await db.get_link_token(token, ttl_hours=-1) is None
        pruned = await db.prune_expired_tokens(ttl_hours=-1)
        assert pruned == 1
    finally:
        await db.close()
