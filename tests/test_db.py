"""Tests for bot.db async SQLite store."""

from __future__ import annotations

from pathlib import Path

from bot.db import BotDatabase


async def test_db_users_requests_and_atomic_decision(tmp_path: Path) -> None:
    db = BotDatabase(tmp_path / "bot.db")
    await db.init()
    try:
        await db.ensure_initial_users(owner_id=100, allowed_ids=(200,))
        assert await db.is_allowed(100) is True
        assert await db.is_allowed(200) is True
        assert await db.is_allowed(300) is False

        # Revoking an initially seeded user persists across restarts
        assert await db.revoke_user(200) is True
        await db.ensure_initial_users(owner_id=100, allowed_ids=(200,))
        assert await db.is_allowed(200) is False

        # First request notifies owner
        status, notify = await db.create_or_get_request(300, "friend", "Ivan")
        assert status == "pending"
        assert notify is True

        # Repeated request inside cooldown does not spam owner
        status2, notify2 = await db.create_or_get_request(300, "friend", "Ivan")
        assert status2 == "pending"
        assert notify2 is False

        # Atomic approve succeeds once; second decision is ignored
        applied, uname, fname = await db.decide_request(300, approve=True, added_by=100)
        assert applied is True
        assert uname == "friend"
        assert fname == "Ivan"
        assert await db.is_allowed(300) is True

        applied_again, _, _ = await db.decide_request(300, approve=False, added_by=100)
        assert applied_again is False
        assert await db.is_allowed(300) is True

        # Reject flow
        await db.create_or_get_request(400, "stranger", "Bob")
        applied_r, _, _ = await db.decide_request(400, approve=False, added_by=100)
        assert applied_r is True
        status_r, notify_r = await db.create_or_get_request(400, "stranger", "Bob")
        assert status_r == "rejected"
        assert notify_r is False
    finally:
        await db.close()


async def test_db_settings_and_link_tokens(tmp_path: Path) -> None:
    db = BotDatabase(tmp_path / "bot.db")
    await db.init()
    try:
        assert await db.get_setting("report_file_id") is None
        await db.set_setting("report_file_id", "BAACAgIAAxk")
        assert await db.get_setting("report_file_id") == "BAACAgIAAxk"
        await db.delete_setting("report_file_id")
        assert await db.get_setting("report_file_id") is None

        token = await db.create_link_token(100, "https://youtu.be/abc", 3.0, 10.0)
        assert len(token) == 8

        rec = await db.get_link_token(token, ttl_hours=24)
        assert rec is not None
        assert rec.user_id == 100
        assert rec.url == "https://youtu.be/abc"
        assert rec.trim_start == 3.0
        assert rec.trim_end == 10.0

        assert await db.get_link_token(token, ttl_hours=-1) is None
        pruned = await db.prune_expired_tokens(ttl_hours=-1)
        assert pruned == 1
    finally:
        await db.close()
