"""Tests for bot.cookies per-domain resolver."""

from __future__ import annotations

from pathlib import Path

from bot.cookies import CookieStore


def test_cookie_resolution_and_fallback(tmp_path: Path) -> None:
    store = CookieStore(tmp_path)
    assert store.resolve_for_url("https://www.instagram.com/reel/abc/") is None
    assert store.list_available() == []

    (tmp_path / "instagram.txt").write_text("# Netscape HTTP Cookie File\n", encoding="utf-8")
    (tmp_path / "youtube.txt").write_text("", encoding="utf-8")  # empty ignored
    (tmp_path / "default.txt").write_text("# default cookies\n", encoding="utf-8")

    assert store.resolve_for_url("https://www.instagram.com/reel/abc/") == (
        tmp_path / "instagram.txt"
    )
    assert store.resolve_for_url("https://instagr.am/p/xyz/") == (tmp_path / "instagram.txt")
    # youtube.txt is empty -> falls back to default.txt
    assert store.resolve_for_url("https://youtu.be/abc") == (tmp_path / "default.txt")
    assert store.resolve_for_url("https://www.tiktok.com/@u/video/1") == (tmp_path / "default.txt")
    assert store.list_available() == ["default.txt", "instagram.txt"]
