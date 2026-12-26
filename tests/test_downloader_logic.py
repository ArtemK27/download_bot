"""Tests for pure routing, sorting, and error classification in bot.downloader."""

from __future__ import annotations

from pathlib import Path

from bot.downloader import (
    classify_ytdlp_error,
    is_instagram_post_url,
    is_no_video_error,
    is_shortlink_url,
    is_tiktok_photo_url,
    sort_carousel_files,
)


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


def test_sort_carousel_files(tmp_path: Path) -> None:
    f2 = tmp_path / "02_slide.webp"
    f1 = tmp_path / "01_slide.jpg"
    fv = tmp_path / "03_clip.mp4"
    fa = tmp_path / "04_track.mp3"
    fempty = tmp_path / "05_empty.jpg"

    f1.write_bytes(b"img1")
    f2.write_bytes(b"img2")
    fv.write_bytes(b"vid")
    fa.write_bytes(b"aud")
    fempty.write_bytes(b"")

    images, videos, audios = sort_carousel_files([f2, f1, fv, fa, fempty])
    assert [p.name for p in images] == ["01_slide.jpg", "02_slide.webp"]
    assert [p.name for p in videos] == ["03_clip.mp4"]
    assert [p.name for p in audios] == ["04_track.mp3"]
