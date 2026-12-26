"""Tests for bot.parser."""

from __future__ import annotations

import pytest

from bot.parser import ParseError, TimeRange, parse_timecode, parse_user_message


def test_parse_timecode_variants() -> None:
    assert parse_timecode("3") == 3.0
    assert parse_timecode("3.5") == 3.5
    assert parse_timecode("0:03") == 3.0
    assert parse_timecode("1:05") == 65.0
    assert parse_timecode("1:02:03") == 3723.0


def test_parse_timecode_invalid() -> None:
    with pytest.raises(ParseError):
        parse_timecode("1:75")
    with pytest.raises(ParseError):
        parse_timecode("-5")
    with pytest.raises(ParseError):
        parse_timecode("abc")


def test_parse_plain_url() -> None:
    req = parse_user_message("https://youtu.be/dQw4w9WgXcQ")
    assert req is not None
    assert req.url == "https://youtu.be/dQw4w9WgXcQ"
    assert req.trim is None
    assert req.requested_height is None
    assert req.audio_only is False


def test_parse_url_strips_trailing_punctuation() -> None:
    req = parse_user_message("Глянь видео (https://www.tiktok.com/@user/video/123456).")
    assert req is not None
    assert req.url == "https://www.tiktok.com/@user/video/123456"


def test_parse_trim_short_seconds() -> None:
    req = parse_user_message("https://youtu.be/abc1080 3-10")
    assert req is not None
    assert req.url == "https://youtu.be/abc1080"
    assert req.trim == TimeRange(3.0, 10.0)
    assert req.requested_height is None  # '1080' inside URL must not trigger quality


def test_parse_trim_with_spaces_and_em_dash() -> None:
    req = parse_user_message("https://youtu.be/abc 1:05 — 1:25 720p")
    assert req is not None
    assert req.trim == TimeRange(65.0, 85.0)
    assert req.requested_height == 720
    assert req.trim.format_label() == "1:05-1:25"


def test_parse_two_colon_timecodes() -> None:
    req = parse_user_message("0:03 0:10 https://youtu.be/abc")
    assert req is not None
    assert req.trim == TimeRange(3.0, 10.0)


def test_parse_audio_and_trim_combined() -> None:
    req = parse_user_message("https://youtu.be/abc 0:15-0:45 mp3")
    assert req is not None
    assert req.audio_only is True
    assert req.trim == TimeRange(15.0, 45.0)


def test_parse_russian_audio_keyword() -> None:
    req = parse_user_message("https://youtu.be/abc аудио")
    assert req is not None
    assert req.audio_only is True


def test_parse_invalid_range_raises() -> None:
    with pytest.raises(ParseError):
        parse_user_message("https://youtu.be/abc 10-3")
    with pytest.raises(ParseError):
        parse_user_message("https://youtu.be/abc 5-5")


def test_parse_no_url_returns_none() -> None:
    assert parse_user_message("просто текст 720 3-10") is None
