"""Tests for pure routing, sorting, carousel chunking, and error classification."""

from __future__ import annotations

from pathlib import Path

from bot.downloader import (
    CarouselItem,
    classify_carousel_files,
    classify_ytdlp_error,
    is_instagram_post_url,
    is_no_video_error,
    is_shortlink_url,
    is_tiktok_photo_url,
    sort_carousel_files,
)
from bot.handlers import chunk_carousel_items


def test_url_routing_helpers() -> None:
    assert is_shortlink_url("https://vm.tiktok.com/ZM12345/") is True
    assert is_shortlink_url("https://vt.tiktok.com/ZS12345/") is True
    assert is_shortlink_url("https://www.youtube.com/watch?v=abc") is False

    assert is_tiktok_photo_url("https://www.tiktok.com/@user/photo/730000000") is True
    assert is_tiktok_photo_url("https://www.tiktok.com/@user/video/730000000") is False

    assert is_instagram_post_url("https://www.instagram.com/p/C_abc123/") is True
    assert is_instagram_post_url("https://www.instagram.com/reel/C_abc123/") is False


def test_error_classification() -> None:
    err_login = classify_ytdlp_error(
        "ERROR: [instagram] Login required to view this content",
        cookie_filename="instagram.txt",
    )
    assert "авторизацию" in err_login.message
    assert err_login.owner_hint is not None and "instagram.txt" in err_login.owner_hint

    err_priv = classify_ytdlp_error("ERROR: Private video. Sign in if you've been granted access")
    assert "авторизацию" in err_priv.message or "приватности" in err_priv.message

    err_unavail = classify_ytdlp_error("ERROR: Video unavailable")
    assert "недоступно" in err_unavail.message

    err_unsup = classify_ytdlp_error("ERROR: Unsupported URL: https://example.com")
    assert "не поддерживается" in err_unsup.message

    assert is_no_video_error("ERROR: [Instagram] abc: There is no video in this post") is True


def test_mixed_carousel_order_preserved(tmp_path: Path) -> None:
    p1 = tmp_path / "001_a.jpg"
    v2 = tmp_path / "002_b.mp4"
    p3 = tmp_path / "003_c.webp"
    a4 = tmp_path / "004_music.mp3"
    fempty = tmp_path / "005_empty.jpg"

    p1.write_bytes(b"img1")
    v2.write_bytes(b"vid2")
    p3.write_bytes(b"img3")
    a4.write_bytes(b"aud")
    fempty.write_bytes(b"")

    visuals, audios = classify_carousel_files([p3, a4, p1, fempty, v2])
    assert [(k, p.name) for k, p in visuals] == [
        ("photo", "001_a.jpg"),
        ("video", "002_b.mp4"),
        ("photo", "003_c.webp"),
    ]
    assert [p.name for p in audios] == ["004_music.mp3"]

    images, videos, audios2 = sort_carousel_files([p3, a4, p1, fempty, v2])
    assert [p.name for p in images] == ["001_a.jpg", "003_c.webp"]
    assert [p.name for p in videos] == ["002_b.mp4"]
    assert [p.name for p in audios2] == ["004_music.mp3"]


def test_carousel_chunking_handles_11_items() -> None:
    items = [CarouselItem(kind="photo", path=Path(f"p{i}.jpg")) for i in range(11)]
    chunks = chunk_carousel_items(items, max_size=10)
    assert [len(c) for c in chunks] == [10, 1]
