"""Tests for bot.captions."""

from __future__ import annotations

from bot.captions import build_carousel_caption, build_video_caption, extract_caption_text
from bot.config import MIB
from bot.parser import TimeRange


def test_tiktok_prefers_description() -> None:
    text = extract_caption_text(
        title="Short title",
        description="Полная шутка из описания ТикТока #мем",
        url="https://www.tiktok.com/@u/video/123",
    )
    assert text == "Полная шутка из описания ТикТока #мем"


def test_youtube_title_plus_short_snippet_skips_links() -> None:
    desc = "https://sponsor.example.com\nСмешная подводка к видео\n#a #b #c #d #e"
    text = extract_caption_text(
        title="Название ролика",
        description=desc,
        url="https://www.youtube.com/watch?v=abc",
    )
    assert "Название ролика" in text
    assert "Смешная подводка к видео" in text
    assert "sponsor.example.com" not in text
    assert "#a #b" not in text


def test_video_caption_includes_quality_badge_and_escapes_html() -> None:
    cap = build_video_caption(
        title="A < B & C > D",
        description=None,
        url="https://youtu.be/abc",
        chosen_height=720,
        size_bytes=int(6.4 * MIB),
        trim=TimeRange(3.0, 10.0),
    )
    assert "A &lt; B &amp; C &gt; D" in cap
    assert "📹 <b>720p</b> · 6.4 МБ · ✂️ 0:03-0:10" in cap


def test_video_caption_truncates_safely_within_telegram_limit() -> None:
    huge = ("Очень длинное описание <прикола> & текст " * 80).strip()
    cap = build_video_caption(
        title=None,
        description=huge,
        url="https://www.instagram.com/reel/abc/",
        chosen_height=480,
        size_bytes=int(12.3 * MIB),
    )
    assert len(cap) <= 1024
    assert cap.endswith("📹 <b>480p</b> · 12.3 МБ")
    assert "…" in cap


def test_carousel_caption_none_when_empty() -> None:
    assert build_carousel_caption(None, None, "https://www.instagram.com/p/abc/") is None
    cap = build_carousel_caption("Title", "Caption <1>", "https://www.instagram.com/p/abc/")
    assert cap == "Caption &lt;1&gt;"
