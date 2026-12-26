"""Tests for bot.quality smart selection rules."""

from __future__ import annotations

from bot.config import MIB, Settings
from bot.parser import TimeRange
from bot.quality import RawFormat, select_quality


def _settings() -> Settings:
    return Settings(
        bot_token="test-token",
        owner_user_id=12345,
        auto_720p_max_mb=10.0,
        hard_max_mb=30.0,
        manual_1080p_max_mb=25.0,
        manual_1080p_max_duration_sec=30,
        max_duration_sec=300,
        max_trim_duration_sec=120,
    )


def _fmt(
    fmt_id: str,
    width: int | None,
    height: int | None,
    mb: float,
    vcodec: str = "avc1.64001f",
    acodec: str = "none",
    ext: str = "mp4",
) -> RawFormat:
    return RawFormat(
        format_id=fmt_id,
        width=width,
        height=height,
        vcodec=vcodec,
        acodec=acodec,
        ext=ext,
        filesize=int(mb * MIB),
        filesize_approx=None,
        tbr=None,
        fps=30.0,
        protocol="https",
    )


def _audio_fmt(fmt_id: str = "140", mb: float = 0.8) -> RawFormat:
    return RawFormat(
        format_id=fmt_id,
        width=None,
        height=None,
        vcodec="none",
        acodec="mp4a.40.2",
        ext="m4a",
        filesize=int(mb * MIB),
        filesize_approx=None,
        tbr=128.0,
        fps=None,
        protocol="https",
    )


def test_auto_picks_720p_when_under_10mb() -> None:
    formats = [
        _fmt("137", 1920, 1080, 14.0),
        _fmt("136", 1280, 720, 7.0),
        _fmt("135", 854, 480, 4.0),
        _audio_fmt("140", 1.0),
    ]
    res = select_quality(formats, duration_sec=25.0, settings=_settings())
    assert res.error_message is None
    assert res.chosen is not None
    assert res.chosen.height == 720
    assert res.chosen.format_spec == "136+140"
    assert res.chosen.needs_transcode is False
    # 1080p button should be offered because duration=25s <= 30s and 15 MB <= 25 MB
    alt_heights = [a.height for a in res.alternatives]
    assert 1080 in alt_heights
    assert 480 in alt_heights


def test_auto_drops_to_480p_when_720p_exceeds_10mb() -> None:
    formats = [
        _fmt("137", 1920, 1080, 22.0),
        _fmt("136", 1280, 720, 12.0),  # 12 + 1 = 13 MB > 10 MB
        _fmt("135", 854, 480, 6.5),
        _audio_fmt("140", 1.0),
    ]
    res = select_quality(formats, duration_sec=90.0, settings=_settings())
    assert res.error_message is None
    assert res.chosen is not None
    assert res.chosen.height == 480
    alt_heights = [a.height for a in res.alternatives]
    assert 720 in alt_heights
    assert 1080 not in alt_heights  # 90s > 30s limit for 1080p


def test_vertical_720x1280_classified_as_720p_not_1080p() -> None:
    formats = [
        _fmt("tt_720", 720, 1280, 5.5, acodec="mp4a.40.2"),
        _fmt("tt_1080", 1080, 1920, 12.0, acodec="mp4a.40.2"),
    ]
    res = select_quality(formats, duration_sec=20.0, settings=_settings())
    assert res.chosen is not None
    assert res.chosen.height == 720
    assert res.chosen.format_spec == "tt_720"


def test_auto_never_picks_1080p_when_720p_or_480p_exists() -> None:
    formats = [
        _fmt("137", 1920, 1080, 6.0),
        _fmt("136", 1280, 720, 4.0),
        _audio_fmt("140", 0.5),
    ]
    res = select_quality(formats, duration_sec=15.0, settings=_settings())
    assert res.chosen is not None
    assert res.chosen.height == 720


def test_manual_1080p_allowed_for_short_video_under_25mb() -> None:
    formats = [
        _fmt("137", 1920, 1080, 17.0),
        _fmt("136", 1280, 720, 8.0),
        _audio_fmt("140", 1.0),
    ]
    res = select_quality(formats, duration_sec=20.0, settings=_settings(), requested_height=1080)
    assert res.error_message is None
    assert res.chosen is not None
    assert res.chosen.height == 1080


def test_manual_1080p_rejected_for_long_or_heavy_video() -> None:
    formats = [
        _fmt("137", 1920, 1080, 18.0),
        _audio_fmt("140", 1.0),
    ]
    too_long = select_quality(
        formats, duration_sec=45.0, settings=_settings(), requested_height=1080
    )
    assert too_long.chosen is None
    assert too_long.error_message is not None and "30 сек" in too_long.error_message

    heavy_formats = [_fmt("137", 1920, 1080, 27.0), _audio_fmt("140", 1.0)]
    too_big = select_quality(
        heavy_formats, duration_sec=20.0, settings=_settings(), requested_height=1080
    )
    assert too_big.chosen is None
    assert too_big.error_message is not None and "25 МБ" in too_big.error_message


def test_long_video_rejected_unless_trimmed() -> None:
    formats = [_fmt("136", 1280, 720, 120.0), _audio_fmt("140", 10.0)]
    rejected = select_quality(formats, duration_sec=1800.0, settings=_settings())
    assert rejected.chosen is None
    assert rejected.error_message is not None and "5 мин" in rejected.error_message

    trimmed = select_quality(
        formats,
        duration_sec=1800.0,
        settings=_settings(),
        trim=TimeRange(100.0, 120.0),
    )
    assert trimmed.error_message is None
    assert trimmed.chosen is not None
    assert trimmed.chosen.height == 720


def test_single_stream_instagram_fallback() -> None:
    formats = [_fmt("ig_only", 1080, 1920, 9.0, acodec="mp4a.40.2")]
    res = select_quality(formats, duration_sec=22.0, settings=_settings())
    assert res.error_message is None
    assert res.chosen is not None
    assert res.chosen.format_spec == "ig_only"
    assert res.chosen.needs_transcode is False
