"""Pure format & quality selection engine (no network calls)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from bot.config import MIB, Settings
from bot.parser import TimeRange, format_seconds

STANDARD_TIERS: tuple[int, ...] = (360, 480, 720, 1080)
VIDEO_CONTAINER_EXTS: frozenset[str] = frozenset({"mp4", "mov", "webm", "mkv", "m4v"})


@dataclass(frozen=True, slots=True)
class RawFormat:
    format_id: str
    height: int | None
    width: int | None
    vcodec: str  # "none" = explicitly no video; "" = unknown
    acodec: str  # "none" = explicitly no audio; "" = unknown
    ext: str
    filesize: int | None
    filesize_approx: int | None
    tbr: float | None
    fps: float | None
    protocol: str

    @property
    def has_video(self) -> bool:
        if self.vcodec == "none":
            return False
        if self.vcodec not in ("", "unknown"):
            return True
        return bool(self.height or self.width or self.ext in VIDEO_CONTAINER_EXTS)

    @property
    def has_audio(self) -> bool:
        if self.acodec == "none":
            return False
        if self.acodec not in ("", "unknown"):
            return True
        # Unknown acodec on a video container (common on Instagram Reels): treat as muxed
        return self.ext in VIDEO_CONTAINER_EXTS and self.has_video

    @property
    def is_h264(self) -> bool:
        vc = self.vcodec.lower()
        return vc.startswith("avc") or "h264" in vc

    @property
    def is_aac(self) -> bool:
        ac = self.acodec.lower()
        return ac.startswith("mp4a") or "aac" in ac

    @property
    def canonical_height(self) -> int | None:
        """Return canonical p-value (min(w, h) so 720x1280 vertical video is 720p, not 1080p)."""
        if self.width and self.height and self.width > 0 and self.height > 0:
            return min(self.width, self.height)
        if self.height and self.height > 0:
            return self.height
        return None


@dataclass(frozen=True, slots=True)
class QualityCandidate:
    height: int
    format_spec: str
    estimated_bytes: int | None
    needs_transcode: bool
    is_progressive: bool
    target_max_height: int | None = None


@dataclass(frozen=True, slots=True)
class SelectionResult:
    chosen: QualityCandidate | None
    alternatives: list[QualityCandidate]
    error_message: str | None = None


def _norm_codec(val: Any) -> str:
    if val is None:
        return ""
    s = str(val).strip().lower()
    return "" if s == "unknown" else s


def parse_raw_formats(info: dict[str, Any]) -> list[RawFormat]:
    result: list[RawFormat] = []
    for item in info.get("formats") or ():
        fmt_id = str(item.get("format_id") or "").strip()
        if not fmt_id:
            continue
        ext = str(item.get("ext") or "").lower()
        if ext in ("mhtml", "jpg", "jpeg", "png", "webp", "vtt", "srt"):
            continue
        result.append(
            RawFormat(
                format_id=fmt_id,
                height=_opt_int(item.get("height")),
                width=_opt_int(item.get("width")),
                vcodec=_norm_codec(item.get("vcodec")),
                acodec=_norm_codec(item.get("acodec")),
                ext=ext,
                filesize=_opt_int(item.get("filesize")),
                filesize_approx=_opt_int(item.get("filesize_approx")),
                tbr=_opt_float(item.get("tbr")),
                fps=_opt_float(item.get("fps")),
                protocol=str(item.get("protocol") or "").lower(),
            )
        )
    return result


def _opt_int(val: Any) -> int | None:
    if val is None:
        return None
    try:
        num = int(val)
        return num if num > 0 else None
    except (TypeError, ValueError):
        return None


def _opt_float(val: Any) -> float | None:
    if val is None:
        return None
    try:
        num = float(val)
        return num if num > 0 else None
    except (TypeError, ValueError):
        return None


def map_to_tier(canonical_height: int) -> int:
    if canonical_height <= 380:
        return 360
    if canonical_height <= 540:
        return 480
    if canonical_height <= 780:
        return 720
    return 1080


def estimate_format_bytes(
    fmt: RawFormat,
    duration_sec: float | None,
    effective_duration_sec: float | None,
    is_trimmed: bool = False,
) -> int | None:
    base_bytes: float | None = None
    if fmt.filesize:
        base_bytes = float(fmt.filesize)
    elif fmt.filesize_approx:
        base_bytes = float(fmt.filesize_approx)
    elif fmt.tbr and duration_sec and duration_sec > 0:
        base_bytes = (fmt.tbr * 1000.0 / 8.0) * duration_sec * 1.08

    if base_bytes is None:
        return None

    if is_trimmed and duration_sec and duration_sec > 0 and effective_duration_sec:
        ratio = min(1.0, max(1e-4, effective_duration_sec / duration_sec))
        return int(base_bytes * ratio * 1.15)
    return int(base_bytes)


def _pick_best_audio(formats: list[RawFormat]) -> RawFormat | None:
    audio_only = [f for f in formats if f.has_audio and not f.has_video]
    if not audio_only:
        return None

    def sort_key(f: RawFormat) -> tuple[int, int, float]:
        is_m4a = 1 if (f.is_aac or f.ext == "m4a") else 0
        tbr = f.tbr or 128.0
        reasonable_tbr = 1 if tbr <= 160.0 else 0
        return (is_m4a, reasonable_tbr, tbr)

    return max(audio_only, key=sort_key)


def build_tier_candidates(
    formats: list[RawFormat],
    duration_sec: float | None,
    effective_duration_sec: float | None,
    is_trimmed: bool = False,
) -> dict[int, QualityCandidate]:
    best_audio = _pick_best_audio(formats)
    audio_bytes = (
        estimate_format_bytes(best_audio, duration_sec, effective_duration_sec, is_trimmed)
        if best_audio is not None
        else None
    )

    by_tier: dict[int, list[tuple[tuple[int, int, int, int, int, int], QualityCandidate]]] = {}

    for fmt in formats:
        if not fmt.has_video:
            continue
        canon_h = fmt.canonical_height
        if canon_h is None:
            continue
        if canon_h > 1120:
            continue

        tier = map_to_tier(canon_h)
        vid_bytes = estimate_format_bytes(fmt, duration_sec, effective_duration_sec, is_trimmed)

        if fmt.has_audio:
            format_spec = fmt.format_id
            est_bytes = vid_bytes
            # Unknown codecs on mp4 are verified by ffprobe; don't force re-encode blindly
            known_video = fmt.vcodec not in ("", "unknown")
            known_audio = fmt.acodec not in ("", "unknown")
            needs_transcode = (known_video and not fmt.is_h264) or (
                known_audio and not fmt.is_aac
            )
            is_progressive = True
            has_audio_track = True
        elif best_audio is not None:
            format_spec = f"{fmt.format_id}+{best_audio.format_id}"
            if vid_bytes is not None and audio_bytes is not None:
                est_bytes = vid_bytes + audio_bytes
            elif vid_bytes is not None:
                est_bytes = int(vid_bytes * 1.12)
            else:
                est_bytes = None
            known_video = fmt.vcodec not in ("", "unknown")
            needs_transcode = (known_video and not fmt.is_h264) or not best_audio.is_aac
            is_progressive = False
            has_audio_track = True
        else:
            format_spec = fmt.format_id
            est_bytes = vid_bytes
            known_video = fmt.vcodec not in ("", "unknown")
            needs_transcode = known_video and not fmt.is_h264
            is_progressive = True
            has_audio_track = False

        candidate = QualityCandidate(
            height=tier,
            format_spec=format_spec,
            estimated_bytes=est_bytes,
            needs_transcode=needs_transcode,
            is_progressive=is_progressive,
        )

        # Rank: audio present -> no-transcode -> higher real resolution within tier
        # -> progressive MP4 (skips merge) -> known size -> smaller size
        rank = (
            0 if has_audio_track else 1,
            0 if not needs_transcode else 1,
            -canon_h,
            0 if (is_progressive and fmt.ext == "mp4") else 1,
            0 if est_bytes is not None else 1,
            est_bytes if est_bytes is not None else 10**12,
        )
        by_tier.setdefault(tier, []).append((rank, candidate))

    result: dict[int, QualityCandidate] = {}
    for tier, ranked in by_tier.items():
        ranked.sort(key=lambda pair: pair[0])
        result[tier] = ranked[0][1]
    return result


def _fits(candidate: QualityCandidate, max_bytes: int) -> bool:
    return candidate.estimated_bytes is None or candidate.estimated_bytes <= max_bytes


def _build_alternatives(
    chosen: QualityCandidate,
    tiers: dict[int, QualityCandidate],
    effective_duration: float | None,
    settings: Settings,
) -> list[QualityCandidate]:
    alts: list[QualityCandidate] = []
    chosen_h = chosen.target_max_height or chosen.height
    for height in (1080, 720, 480, 360):
        if height == chosen_h or height not in tiers:
            continue
        cand = tiers[height]
        if height == 1080:
            if (
                effective_duration is not None
                and effective_duration > settings.manual_1080p_max_duration_sec
            ):
                continue
            if not _fits(cand, settings.manual_1080p_max_bytes):
                continue
        else:
            if not _fits(cand, settings.hard_max_bytes):
                continue
            if height == 360 and (480 in tiers or chosen_h == 480):
                continue
        alts.append(cand)
        if len(alts) >= 3:
            break
    return alts


def select_quality(
    formats: list[RawFormat],
    duration_sec: float | None,
    settings: Settings,
    trim: TimeRange | None = None,
    requested_height: int | None = None,
) -> SelectionResult:
    # 1. Duration validation
    if trim is not None:
        if trim.duration > settings.max_trim_duration_sec:
            return SelectionResult(
                chosen=None,
                alternatives=[],
                error_message=(
                    f"Фрагмент длится {format_seconds(trim.duration)} — "
                    f"максимум для нарезки {settings.max_trim_duration_sec // 60} мин."
                ),
            )
        if duration_sec is not None and trim.start >= duration_sec:
            return SelectionResult(
                chosen=None,
                alternatives=[],
                error_message=(
                    f"Начало таймкода ({format_seconds(trim.start)}) больше длины видео "
                    f"({format_seconds(duration_sec)})."
                ),
            )
        effective_duration: float | None = (
            min(trim.end, duration_sec) - trim.start if duration_sec else trim.duration
        )
    else:
        if duration_sec is not None and duration_sec > settings.max_duration_sec:
            max_min = settings.max_duration_sec // 60
            return SelectionResult(
                chosen=None,
                alternatives=[],
                error_message=(
                    f"Видео длится {format_seconds(duration_sec)} — лимит {max_min} мин.\n"
                    f"Чтобы вырезать фрагмент, пришли ссылку с таймкодом, например:\n"
                    f"<ссылка> 0:10-0:40"
                ),
            )
        effective_duration = duration_sec

    tiers = build_tier_candidates(
        formats=formats,
        duration_sec=duration_sec,
        effective_duration_sec=effective_duration,
        is_trimmed=trim is not None,
    )
    if not tiers:
        return SelectionResult(
            chosen=None,
            alternatives=[],
            error_message="Не нашёл подходящих видеопотоков для этой ссылки.",
        )

    # 2. Manual quality selection
    if requested_height is not None:
        if requested_height == 1080:
            if (
                effective_duration is not None
                and effective_duration > settings.manual_1080p_max_duration_sec
            ):
                return SelectionResult(
                    chosen=None,
                    alternatives=[],
                    error_message=(
                        f"1080p доступно только для коротких видео до "
                        f"{settings.manual_1080p_max_duration_sec} сек."
                    ),
                )
            limit_bytes = settings.manual_1080p_max_bytes
            limit_mb = settings.manual_1080p_max_mb
        else:
            limit_bytes = settings.hard_max_bytes
            limit_mb = settings.hard_max_mb

        eligible_heights = [h for h in sorted(tiers, reverse=True) if h <= requested_height]
        if eligible_heights:
            cand = tiers[eligible_heights[0]]
            if not _fits(cand, limit_bytes):
                est_mb = (cand.estimated_bytes or 0) / MIB
                return SelectionResult(
                    chosen=None,
                    alternatives=[],
                    error_message=(
                        f"В {cand.height}p видео весит ~{est_mb:.1f} МБ — "
                        f"это больше лимита {limit_mb:g} МБ."
                    ),
                )
            alts = _build_alternatives(cand, tiers, effective_duration, settings)
            return SelectionResult(chosen=cand, alternatives=alts)

        # Only higher tiers exist (e.g. single 1080p stream when user asked for 480p) -> downscale
        smallest = tiers[min(tiers)]
        cand = QualityCandidate(
            height=requested_height,
            format_spec=smallest.format_spec,
            estimated_bytes=smallest.estimated_bytes,
            needs_transcode=True,
            is_progressive=smallest.is_progressive,
            target_max_height=requested_height,
        )
        alts = _build_alternatives(cand, tiers, effective_duration, settings)
        return SelectionResult(chosen=cand, alternatives=alts)

    # 3. Auto selection: 720p (<= 10 MB) -> 480p (<= 30 MB) -> 360p (<= 30 MB) -> fallback
    chosen: QualityCandidate | None = None
    prefer_480_over_unknown_720 = (
        720 in tiers
        and tiers[720].estimated_bytes is None
        and 480 in tiers
        and effective_duration is not None
        and effective_duration > 60
    )

    if 720 in tiers and not prefer_480_over_unknown_720 and _fits(
        tiers[720], settings.auto_720p_max_bytes
    ):
        chosen = tiers[720]
    elif 480 in tiers and _fits(tiers[480], settings.hard_max_bytes):
        chosen = tiers[480]
    elif 360 in tiers and _fits(tiers[360], settings.hard_max_bytes):
        chosen = tiers[360]
    elif 720 in tiers and _fits(tiers[720], settings.hard_max_bytes):
        chosen = tiers[720]
    elif 1080 in tiers:
        cand_1080 = tiers[1080]
        is_compact_single = _fits(cand_1080, settings.auto_720p_max_bytes) or (
            effective_duration is not None
            and effective_duration <= settings.manual_1080p_max_duration_sec
            and _fits(cand_1080, settings.manual_1080p_max_bytes)
        )
        if is_compact_single:
            chosen = cand_1080
        else:
            # Heavy single 1080p stream -> downscale to 720p/480p instead of auto-sending 1080p
            target_h = 480 if (cand_1080.estimated_bytes or 0) > 15 * MIB else 720
            chosen = QualityCandidate(
                height=target_h,
                format_spec=cand_1080.format_spec,
                estimated_bytes=cand_1080.estimated_bytes,
                needs_transcode=True,
                is_progressive=cand_1080.is_progressive,
                target_max_height=target_h,
            )

    if chosen is None:
        smallest = tiers[min(tiers)]
        chosen = QualityCandidate(
            height=smallest.height,
            format_spec=smallest.format_spec,
            estimated_bytes=smallest.estimated_bytes,
            needs_transcode=True,
            is_progressive=smallest.is_progressive,
        )

    alts = _build_alternatives(chosen, tiers, effective_duration, settings)
    return SelectionResult(chosen=chosen, alternatives=alts)
