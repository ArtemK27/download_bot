"""Async ffmpeg, ffprobe, and Pillow media processing helpers."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import signal
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from PIL import Image, ImageOps

from bot.parser import TimeRange

logger = logging.getLogger(__name__)

TELEGRAM_HARD_CAP_BYTES = 49 * 1024 * 1024
TELEGRAM_THUMB_MAX_BYTES = 195 * 1024
TELEGRAM_PHOTO_MAX_BYTES = int(9.5 * 1024 * 1024)

# Guard Pillow against decompression bombs on 384 MB container
Image.MAX_IMAGE_PIXELS = 40_000_000


class MediaError(RuntimeError):
    """Raised when local ffmpeg/ffprobe/Pillow processing fails."""


@dataclass(frozen=True, slots=True)
class MediaMeta:
    width: int
    height: int
    duration: float
    vcodec: str
    acodec: str
    size_bytes: int


def _kill_process_tree(proc: asyncio.subprocess.Process) -> None:
    if proc.returncode is not None:
        return
    if os.name == "posix" and proc.pid:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
            return
        except ProcessLookupError:
            return
        except OSError:
            pass
    try:
        proc.kill()
    except ProcessLookupError:
        pass


async def _run_proc(cmd: list[str], timeout: int = 180) -> tuple[int, bytes, bytes]:
    kwargs: dict[str, Any] = {
        "stdout": asyncio.subprocess.PIPE,
        "stderr": asyncio.subprocess.PIPE,
    }
    if os.name == "posix":
        kwargs["start_new_session"] = True

    proc = await asyncio.create_subprocess_exec(*cmd, **kwargs)
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except TimeoutError as exc:
        _kill_process_tree(proc)
        await proc.communicate()
        raise MediaError("Обработка видео заняла слишком много времени.") from exc
    except asyncio.CancelledError:
        _kill_process_tree(proc)
        await proc.communicate()
        raise
    return proc.returncode or 0, stdout, stderr


def _extract_rotation(video_stream: dict[str, Any]) -> int:
    tags = video_stream.get("tags") or {}
    if "rotate" in tags:
        try:
            return int(round(float(tags["rotate"])))
        except (TypeError, ValueError):
            pass
    for side_data in video_stream.get("side_data_list") or ():
        if "rotation" in side_data:
            try:
                return int(round(float(side_data["rotation"])))
            except (TypeError, ValueError):
                pass
    return 0


async def probe_media(path: Path) -> MediaMeta:
    rc, stdout, stderr = await _run_proc(
        [
            "ffprobe",
            "-v",
            "quiet",
            "-print_format",
            "json",
            "-show_format",
            "-show_streams",
            str(path),
        ],
        timeout=30,
    )
    if rc != 0:
        raise MediaError(f"ffprobe failed: {stderr.decode(errors='ignore')[:200]}")

    data = json.loads(stdout.decode("utf-8", errors="replace"))
    streams = data.get("streams") or []
    fmt = data.get("format") or {}

    vstream = next((s for s in streams if s.get("codec_type") == "video"), None)
    astream = next((s for s in streams if s.get("codec_type") == "audio"), None)

    width = int(vstream.get("width") or 0) if vstream else 0
    height = int(vstream.get("height") or 0) if vstream else 0
    if vstream is not None:
        rotation = abs(_extract_rotation(vstream)) % 360
        if rotation in (90, 270):
            width, height = height, width

    duration = 0.0
    for source in (fmt.get("duration"), vstream.get("duration") if vstream else None):
        if source is not None:
            try:
                val = float(source)
                if val > 0:
                    duration = val
                    break
            except (TypeError, ValueError):
                pass

    vcodec = str(vstream.get("codec_name") or "").lower() if vstream else ""
    acodec = str(astream.get("codec_name") or "").lower() if astream else ""
    size_bytes = path.stat().st_size if path.exists() else 0

    return MediaMeta(
        width=width,
        height=height,
        duration=duration,
        vcodec=vcodec,
        acodec=acodec,
        size_bytes=size_bytes,
    )


async def make_thumbnail(video_path: Path, out_path: Path, duration: float) -> Path | None:
    seek_sec = min(1.0, max(0.0, duration / 3.0))
    try:
        rc, _, _ = await _run_proc(
            [
                "ffmpeg",
                "-y",
                "-threads",
                "1",
                "-filter_threads",
                "1",
                "-ss",
                f"{seek_sec:.2f}",
                "-i",
                str(video_path),
                "-vframes",
                "1",
                "-vf",
                "scale=320:320:force_original_aspect_ratio=decrease",
                "-q:v",
                "4",
                str(out_path),
            ],
            timeout=10,
        )
    except MediaError:
        return None

    if rc != 0 or not out_path.is_file() or out_path.stat().st_size == 0:
        return None
    if out_path.stat().st_size > TELEGRAM_THUMB_MAX_BYTES:
        small_path = out_path.with_suffix(".small.jpg")
        try:
            rc2, _, _ = await _run_proc(
                [
                    "ffmpeg",
                    "-y",
                    "-threads",
                    "1",
                    "-i",
                    str(out_path),
                    "-q:v",
                    "12",
                    str(small_path),
                ],
                timeout=10,
            )
            if rc2 == 0 and small_path.is_file() and small_path.stat().st_size > 0:
                small_path.replace(out_path)
        except MediaError:
            return None
    if out_path.is_file() and out_path.stat().st_size <= TELEGRAM_THUMB_MAX_BYTES:
        return out_path
    return None


def _scale_filter_for_height(target_height: int) -> str:
    return (
        f"scale='if(gt(iw,ih),-2,min(iw,{target_height}))':"
        f"'if(gt(iw,ih),min(ih,{target_height}),-2)',"
        "scale=trunc(iw/2)*2:trunc(ih/2)*2"
    )


async def ensure_telegram_mp4(
    src_path: Path,
    out_path: Path,
    max_bytes: int,
    trim: TimeRange | None = None,
    target_max_height: int | None = None,
    timeout: int = 180,
) -> tuple[Path, MediaMeta, str]:
    """Ensure Telegram-compatible H.264/AAC MP4 strictly within max_bytes.

    Returns (output_path, final_meta, mode) where mode is 'copy', 'audio_only', or 'reencode'.
    """
    meta = await probe_media(src_path)
    strict_cap = min(max_bytes, TELEGRAM_HARD_CAP_BYTES)
    min_dim = min(meta.width, meta.height) if (meta.width and meta.height) else 0
    needs_downscale = bool(target_max_height and min_dim > target_max_height + 40)
    needs_shrink = meta.size_bytes > strict_cap
    video_ok = meta.vcodec == "h264"
    audio_ok = meta.acodec in ("aac", "")

    temp_target = out_path if out_path != src_path else out_path.with_suffix(".fixed.mp4")

    # Path 1: Fast remux (zero re-encoding)
    if trim is None and not needs_downscale and not needs_shrink and video_ok and audio_ok:
        rc, _, stderr = await _run_proc(
            [
                "ffmpeg",
                "-y",
                "-threads",
                "1",
                "-i",
                str(src_path),
                "-c",
                "copy",
                "-movflags",
                "+faststart",
                str(temp_target),
            ],
            timeout=timeout,
        )
        if rc == 0 and temp_target.is_file() and 0 < temp_target.stat().st_size <= strict_cap:
            if temp_target != out_path:
                temp_target.replace(out_path)
            final_meta = MediaMeta(
                width=meta.width,
                height=meta.height,
                duration=meta.duration,
                vcodec=meta.vcodec,
                acodec=meta.acodec,
                size_bytes=out_path.stat().st_size,
            )
            return out_path, final_meta, "copy"
        if rc != 0:
            logger.warning(
                "Fast remux failed, falling back to re-encode: %s",
                stderr.decode(errors="ignore")[:200],
            )

    # Path 2: H.264 video copy + AAC audio transcode only
    if trim is None and not needs_downscale and not needs_shrink and video_ok and not audio_ok:
        rc, _, stderr = await _run_proc(
            [
                "ffmpeg",
                "-y",
                "-threads",
                "1",
                "-i",
                str(src_path),
                "-c:v",
                "copy",
                "-c:a",
                "aac",
                "-b:a",
                "128k",
                "-threads:a",
                "1",
                "-movflags",
                "+faststart",
                str(temp_target),
            ],
            timeout=timeout,
        )
        if rc == 0 and temp_target.is_file() and 0 < temp_target.stat().st_size <= strict_cap:
            if temp_target != out_path:
                temp_target.replace(out_path)
            final_meta = MediaMeta(
                width=meta.width,
                height=meta.height,
                duration=meta.duration,
                vcodec="h264",
                acodec="aac",
                size_bytes=out_path.stat().st_size,
            )
            return out_path, final_meta, "audio_only"
        if rc != 0:
            logger.warning(
                "Audio-only transcode failed, falling back to full re-encode: %s",
                stderr.decode(errors="ignore")[:200],
            )

    # Path 3: Controlled single-threaded re-encode (trim, codec fix, downscale, or shrink)
    eff_duration = (
        max(1.0, trim.duration) if trim is not None else max(1.0, meta.duration or 30.0)
    )
    shrink_mode = needs_shrink

    for attempt in range(2):
        cmd = ["ffmpeg", "-y", "-threads", "1", "-filter_threads", "1"]
        if trim is not None:
            cmd.extend(
                ["-ss", f"{trim.start:.3f}", "-i", str(src_path), "-t", f"{trim.duration:.3f}"]
            )
        else:
            cmd.extend(["-i", str(src_path)])

        scale_h = target_max_height
        if shrink_mode or attempt == 1:
            factor = 0.86 if attempt == 0 else 0.70
            audio_bps = 96_000
            target_total_bps = int((strict_cap * factor * 8) / eff_duration)
            video_bps = max(200_000, target_total_bps - audio_bps)
            if (video_bps < 650_000 or attempt == 1) and (scale_h is None or scale_h > 480):
                if min_dim == 0 or min_dim > 480:
                    scale_h = 480
            video_args = [
                "-c:v",
                "libx264",
                "-preset",
                "veryfast",
                "-threads:v",
                "1",
                "-b:v",
                str(video_bps),
                "-maxrate",
                str(int(video_bps * 1.15)),
                "-bufsize",
                str(int(video_bps * 1.8)),
                "-pix_fmt",
                "yuv420p",
            ]
            audio_args = ["-c:a", "aac", "-b:a", "96k", "-threads:a", "1"]
        else:
            video_args = [
                "-c:v",
                "libx264",
                "-preset",
                "veryfast",
                "-threads:v",
                "1",
                "-crf",
                "23",
                "-pix_fmt",
                "yuv420p",
            ]
            audio_args = ["-c:a", "aac", "-b:a", "128k", "-threads:a", "1"]

        if scale_h:
            cmd.extend(["-vf", _scale_filter_for_height(scale_h)])
        else:
            cmd.extend(["-vf", "scale=trunc(iw/2)*2:trunc(ih/2)*2"])

        cmd.extend(video_args)
        cmd.extend(audio_args)
        cmd.extend(["-movflags", "+faststart", str(temp_target)])

        rc, _, stderr = await _run_proc(cmd, timeout=timeout)
        if rc != 0 or not temp_target.is_file() or temp_target.stat().st_size == 0:
            raise MediaError(
                f"Ошибка обработки видео ffmpeg: {stderr.decode(errors='ignore')[-250:]}"
            )

        if temp_target.stat().st_size <= strict_cap:
            if temp_target != out_path:
                temp_target.replace(out_path)
            final_meta = await probe_media(out_path)
            return out_path, final_meta, "reencode"

        shrink_mode = True

    mb = temp_target.stat().st_size / (1024 * 1024)
    limit_mb = strict_cap / (1024 * 1024)
    raise MediaError(f"Итоговый файл весит {mb:.1f} МБ — больше лимита ({limit_mb:.0f} МБ).")


def _normalize_photo_sync(src_path: Path, out_path: Path) -> Path:
    with Image.open(src_path) as raw_img:
        if raw_img.format == "JPEG" and max(raw_img.size) > 2560:
            raw_img.draft("RGB", (2560, 2560))
        img = ImageOps.exif_transpose(raw_img)
        if img.mode != "RGB":
            img = img.convert("RGB")
        w, h = img.size
        max_side = max(w, h)
        if max_side > 2560 or (w + h) > 9500:
            scale = min(2560 / max_side, 9500 / (w + h))
            new_size = (max(1, int(w * scale)), max(1, int(h * scale)))
            img = img.resize(new_size, Image.Resampling.LANCZOS)

        img.save(out_path, format="JPEG", quality=90, optimize=True)
        if out_path.stat().st_size > TELEGRAM_PHOTO_MAX_BYTES:
            img.save(out_path, format="JPEG", quality=76, optimize=True)
    return out_path


async def normalize_photo_for_telegram(src_path: Path, out_path: Path) -> Path:
    return await asyncio.to_thread(_normalize_photo_sync, src_path, out_path)


async def extract_audio_mp3(
    src_path: Path,
    out_path: Path,
    max_bytes: int,
    trim: TimeRange | None = None,
    timeout: int = 180,
) -> Path:
    strict_cap = min(max_bytes, TELEGRAM_HARD_CAP_BYTES)
    for bitrate in ("192k", "128k"):
        cmd = ["ffmpeg", "-y", "-threads", "1"]
        if trim is not None:
            cmd.extend(
                ["-ss", f"{trim.start:.3f}", "-i", str(src_path), "-t", f"{trim.duration:.3f}"]
            )
        else:
            cmd.extend(["-i", str(src_path)])
        cmd.extend(["-vn", "-c:a", "libmp3lame", "-b:a", bitrate, "-threads:a", "1", str(out_path)])
        rc, _, stderr = await _run_proc(cmd, timeout=timeout)
        if rc != 0 or not out_path.is_file() or out_path.stat().st_size == 0:
            raise MediaError(f"Не удалось извлечь аудио: {stderr.decode(errors='ignore')[-200:]}")
        if out_path.stat().st_size <= strict_cap:
            return out_path

    mb = out_path.stat().st_size / (1024 * 1024)
    raise MediaError(f"Аудиофайл весит {mb:.1f} МБ — больше допустимого лимита.")


async def get_tool_versions() -> dict[str, str]:
    tools = {
        "yt-dlp": ["yt-dlp", "--version"],
        "gallery-dl": ["gallery-dl", "--version"],
        "deno": ["deno", "--version"],
        "ffmpeg": ["ffmpeg", "-version"],
    }
    versions: dict[str, str] = {}
    for name, cmd in tools.items():
        try:
            rc, stdout, _ = await _run_proc(cmd, timeout=10)
            if rc == 0:
                first_line = stdout.decode("utf-8", errors="replace").strip().splitlines()[0]
                versions[name] = first_line
            else:
                versions[name] = "error"
        except Exception:
            versions[name] = "missing"
    return versions
