"""Tests for bot.captions."""

from __future__ import annotations

from bot.captions import (
    build_carousel_caption,
    build_video_caption,
    extract_caption_text,
    format_video_meta_line,
)
from bot.config import MIB
from bot.parser import TimeRange


def test_tiktok_prefers_description_and_keeps_hashtags() -> None:
    text = extract_caption_text(
        title="Short title",
        description="Полная шутка из описания ТикТока #мем #прикол #юмор #рек",
        url="https://www.tiktok.com/@u/video/123",
    )
    assert text == "Полная шутка из описания ТикТока #мем #прикол #юмор #рек"


def test_youtube_keeps_title_description_and_hashtags() -> None:
    desc = "Смешная подводка к видео\n#a #b #c #d #e"
    text = extract_caption_text(
        title="Название ролика",
        description=desc,
        url="https://www.youtube.com/watch?v=abc",
    )
    assert "Название ролика" in text
    assert "Смешная подводка к видео" in text
    assert "#a #b #c #d #e" in text


def test_video_caption_has_only_description_without_size_badge() -> None:
    cap = build_video_caption(
        title="A < B & C > D",
        description=None,
        url="https://youtu.be/abc",
    )
    assert cap == "A &lt; B &amp; C &gt; D"
    assert build_video_caption(None, None, "https://youtu.be/abc") is None


def test_format_video_meta_line() -> None:
    assert format_video_meta_line(720, int(6.4 * MIB)) == "📹 <b>720p</b> · 6.4 МБ"
    assert (
        format_video_meta_line(720, int(6.4 * MIB), TimeRange(3.0, 10.0))
        == "📹 <b>720p</b> · 6.4 МБ · ✂️ 0:03-0:10"
    )


def test_video_caption_truncates_safely_within_telegram_limit() -> None:
    huge = ("Очень длинное описание <прикола> & текст #мем " * 80).strip()
    cap = build_video_caption(
        title=None,
        description=huge,
        url="https://www.instagram.com/reel/abc/",
    )
    assert cap is not None
    assert len(cap) <= 1024
    assert cap.endswith("…")


def test_carousel_caption_none_when_empty() -> None:
    assert build_carousel_caption(None, None, "https://www.instagram.com/p/abc/") is None
    cap = build_carousel_caption("Title", "Caption <1>", "https://www.instagram.com/p/abc/")
    assert cap == "Caption &lt;1&gt;"
