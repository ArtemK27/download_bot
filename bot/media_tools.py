"""Async ffmpeg, ffprobe, and Pillow media processing helpers."""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from PIL import Image, ImageOps

from bot.parser import TimeRange

logger = logging.getLogger(__name__)

TELEGRAM_HARD_CAP_BYTES = 49 * 1024 * 1024
TELEGRAM_THUMB_MAX_BYTES = 195 * 1024
TELEGRAM_PHOTO_MAX_BYTES = int(9.5 * 1024 * 1024)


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


async def _run_proc(cmd: list[str], timeout: int = 180) -> tuple[int, bytes, bytes]:
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except TimeoutError as exc:
        proc.kill()
        await proc.communicate()
        raise MediaError("Обработка видео заняла слишком много времени.") from exc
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
    rc, _, _ = await _run_proc(
        [
            "ffmpeg",
            "-y",
            "-threads",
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
        timeout=30,
    )
    if rc != 0 or not out_path.is_file() or out_path.stat().st_size == 0:
        return None
    if out_path.stat().st_size > TELEGRAM_THUMB_MAX_BYTES:
        await _run_proc(
            [
                "ffmpeg",
                "-y",
                "-threads",
                "1",
                "-i",
                str(out_path),
                "-q:v",
                "12",
                str(out_path),
            ],
            timeout=15,
        )
    if out_path.is_file() and out_path.stat().st_size <= TELEGRAM_THUMB_MAX_BYTES:
        return out_path
    return None


async def ensure_telegram_mp4(
    src_path: Path,
    out_path: Path,
    max_bytes: int,
    trim: TimeRange | None = None,
    force_reencode: bool = False,
    timeout: int = 180,
) -> Path:
    meta = await probe_media(src_path)
    hard_cap = min(int(max_bytes * 1.05), TELEGRAM_HARD_CAP_BYTES)
    needs_shrink = meta.size_bytes > hard_cap
    is_compatible = meta.vcodec == "h264" and meta.acodec in ("aac", "")

    temp_target = out_path if out_path != src_path else out_path.with_suffix(".fixed.mp4")

    if trim is None and not force_reencode and not needs_shrink and is_compatible:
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
        if rc == 0 and temp_target.is_file() and temp_target.stat().st_size > 0:
            if temp_target != out_path:
                temp_target.replace(out_path)
            return out_path
        logger.warning(
            "Fast remux failed, falling back to re-encode: %s",
            stderr.decode(errors="ignore")[:200],
        )

    # Re-encode path (trimming, codec compatibility, or size shrinking)
    cmd = ["ffmpeg", "-y", "-threads", "1"]
    if trim is not None:
        cmd.extend(["-ss", f"{trim.start:.3f}", "-i", str(src_path), "-t", f"{trim.duration:.3f}"])
        eff_duration = max(1.0, trim.duration)
    else:
        cmd.extend(["-i", str(src_path)])
        eff_duration = max(1.0, meta.duration or 30.0)

    vf_filters: list[str] = []
    if needs_shrink:
        audio_bps = 96_000
        target_total_bps = int((max_bytes * 0.88 * 8) / eff_duration)
        video_bps = max(250_000, target_total_bps - audio_bps)
        if video_bps < 650_000 and min(meta.width or 720, meta.height or 720) > 480:
            vf_filters.append("scale='if(gt(iw,ih),-2,480)':'if(gt(iw,ih),480,-2)'")
        video_args = [
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-b:v",
            str(video_bps),
            "-maxrate",
            str(int(video_bps * 1.2)),
            "-bufsize",
            str(int(video_bps * 2.0)),
            "-pix_fmt",
            "yuv420p",
        ]
        audio_args = ["-c:a", "aac", "-b:a", "96k"]
    else:
        video_args = [
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            "23",
            "-pix_fmt",
            "yuv420p",
        ]
        audio_args = ["-c:a", "aac", "-b:a", "128k"]

    if vf_filters:
        cmd.extend(["-vf", ",".join(vf_filters)])
    else:
        # Ensure even dimensions for libx264 yuv420p
        cmd.extend(["-vf", "scale=trunc(iw/2)*2:trunc(ih/2)*2"])

    cmd.extend(video_args)
    cmd.extend(audio_args)
    cmd.extend(["-movflags", "+faststart", str(temp_target)])

    rc, _, stderr = await _run_proc(cmd, timeout=timeout)
    if rc != 0 or not temp_target.is_file() or temp_target.stat().st_size == 0:
        raise MediaError(f"Ошибка обработки видео ffmpeg: {stderr.decode(errors='ignore')[-250:]}")

    if temp_target != out_path:
        temp_target.replace(out_path)

    final_size = out_path.stat().st_size
    if final_size > TELEGRAM_HARD_CAP_BYTES:
        mb = final_size / (1024 * 1024)
        raise MediaError(f"Итоговый файл весит {mb:.1f} МБ — больше лимита Telegram (50 МБ).")
    return out_path


def _normalize_photo_sync(src_path: Path, out_path: Path) -> Path:
    with Image.open(src_path) as raw_img:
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
    for bitrate in ("192k", "128k"):
        cmd = ["ffmpeg", "-y", "-threads", "1"]
        if trim is not None:
            cmd.extend(
                ["-ss", f"{trim.start:.3f}", "-i", str(src_path), "-t", f"{trim.duration:.3f}"]
            )
        else:
            cmd.extend(["-i", str(src_path)])
        cmd.extend(["-vn", "-c:a", "libmp3lame", "-b:a", bitrate, str(out_path)])
        rc, _, stderr = await _run_proc(cmd, timeout=timeout)
        if rc != 0 or not out_path.is_file() or out_path.stat().st_size == 0:
            raise MediaError(f"Не удалось извлечь аудио: {stderr.decode(errors='ignore')[-200:]}")
        if out_path.stat().st_size <= min(max_bytes, TELEGRAM_HARD_CAP_BYTES):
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
