"""Tests for bot.quality smart selection rules."""

from __future__ import annotations

from bot.config import MIB, Settings
from bot.parser import TimeRange
from bot.quality import RawFormat, parse_raw_formats, select_quality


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
    alt_heights = [a.height for a in res.alternatives]
    assert 1080 in alt_heights
    assert 480 in alt_heights


def test_auto_drops_to_480p_when_720p_exceeds_10mb() -> None:
    formats = [
        _fmt("137", 1920, 1080, 22.0),
        _fmt("136", 1280, 720, 12.0),
        _fmt("135", 854, 480, 6.5),
        _audio_fmt("140", 1.0),
    ]
    res = select_quality(formats, duration_sec=90.0, settings=_settings())
    assert res.error_message is None
    assert res.chosen is not None
    assert res.chosen.height == 480
    alt_heights = [a.height for a in res.alternatives]
    assert 720 in alt_heights
    assert 1080 not in alt_heights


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


def test_single_stream_instagram_compact_vs_heavy() -> None:
    # Compact 9 MB short reel passes through directly without transcode
    compact = [_fmt("ig_only", 1080, 1920, 9.0, acodec="mp4a.40.2")]
    res = select_quality(compact, duration_sec=22.0, settings=_settings())
    assert res.error_message is None
    assert res.chosen is not None
    assert res.chosen.format_spec == "ig_only"
    assert res.chosen.needs_transcode is False

    # Heavy 27 MB 90s single 1080p stream gets downscaled instead of auto-sending 1080p
    heavy = [_fmt("ig_heavy", 1080, 1920, 27.0, acodec="mp4a.40.2")]
    res_heavy = select_quality(heavy, duration_sec=90.0, settings=_settings())
    assert res_heavy.chosen is not None
    assert res_heavy.chosen.needs_transcode is True
    assert res_heavy.chosen.target_max_height == 480


def test_manual_480p_on_1080p_only_sets_downscale_target() -> None:
    formats = [_fmt("only_1080", 1080, 1920, 20.0, acodec="mp4a.40.2")]
    res = select_quality(formats, duration_sec=60.0, settings=_settings(), requested_height=480)
    assert res.chosen is not None
    assert res.chosen.height == 480
    assert res.chosen.target_max_height == 480
    assert res.chosen.needs_transcode is True


def test_360p_beats_144p_and_240p_within_tier() -> None:
    formats = [
        _fmt("144", 256, 144, 1.0),
        _fmt("240", 426, 240, 2.0),
        _fmt("360", 640, 360, 4.0),
        _audio_fmt("140", 1.0),
    ]
    res = select_quality(formats, duration_sec=120.0, settings=_settings())
    assert res.chosen is not None
    assert res.chosen.format_spec == "360+140"


def test_instagram_unknown_vcodec_is_accepted() -> None:
    info = {
        "formats": [
            {
                "format_id": "ig_mp4",
                "width": 720,
                "height": 1280,
                "ext": "mp4",
                "vcodec": None,
                "acodec": None,
                "filesize": int(5.0 * MIB),
            }
        ]
    }
    raw = parse_raw_formats(info)
    res = select_quality(raw, duration_sec=15.0, settings=_settings())
    assert res.error_message is None
    assert res.chosen is not None
    assert res.chosen.format_spec == "ig_mp4"


def test_audio_stream_beats_mute_video_stream() -> None:
    formats = [
        _fmt("mute_360", 640, 360, 4.0, acodec="none"),
        _fmt("muxed_360", 640, 360, 6.0, acodec="mp4a.40.2"),
    ]
    res = select_quality(formats, duration_sec=50.0, settings=_settings())
    assert res.chosen is not None
    assert res.chosen.format_spec == "muxed_360"


def test_short_trim_from_1h_video_not_clamped_at_0_01() -> None:
    formats = [_fmt("720", 1280, 720, 1200.0), _audio_fmt("140", 60.0)]
    res = select_quality(
        formats, duration_sec=3600.0, settings=_settings(), trim=TimeRange(100.0, 105.0)
    )
    assert res.chosen is not None
    assert res.chosen.height == 720
    assert res.chosen.estimated_bytes is not None
    assert res.chosen.estimated_bytes < 5 * MIB
