"""Async yt-dlp + gallery-dl download orchestrator with Russian error mapping."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import signal
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx

from bot.config import MIB, Settings
from bot.cookies import CookieStore
from bot.media_tools import (
    MediaError,
    MediaMeta,
    ensure_telegram_mp4,
    extract_audio_mp3,
    make_thumbnail,
    normalize_photo_for_telegram,
    probe_media,
)
from bot.parser import ParsedRequest, format_seconds
from bot.quality import QualityCandidate, parse_raw_formats, select_quality

logger = logging.getLogger(__name__)

StatusCallback = Callable[[str], Awaitable[None]]

SHORTLINK_HOSTS: frozenset[str] = frozenset(
    {
        "vm.tiktok.com",
        "vt.tiktok.com",
        "instagr.am",
        "t.co",
        "pin.it",
    }
)

IMAGE_EXTS: frozenset[str] = frozenset({".jpg", ".jpeg", ".png", ".webp", ".bmp", ".heic"})
VIDEO_EXTS: frozenset[str] = frozenset({".mp4", ".mov", ".mkv", ".webm", ".m4v"})
AUDIO_EXTS: frozenset[str] = frozenset({".mp3", ".m4a", ".ogg", ".opus", ".aac", ".wav"})

PROBE_CACHE_MAX_ITEMS = 20
PROBE_CACHE_TTL_SEC = 300.0
RAW_MAX_FILESIZE = "80M"


class DownloadError(Exception):
    def __init__(self, message: str, owner_hint: str | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.owner_hint = owner_hint


@dataclass(frozen=True, slots=True)
class VideoResult:
    path: Path
    meta: MediaMeta
    thumb_path: Path | None
    chosen_height: int
    alternatives: list[QualityCandidate]
    title: str | None = None
    description: str | None = None
    resolved_url: str = ""


@dataclass(frozen=True, slots=True)
class AudioResult:
    path: Path
    duration: int
    title: str | None = None
    performer: str | None = None


@dataclass(frozen=True, slots=True)
class CarouselItem:
    kind: str  # "photo" | "video"
    path: Path
    meta: MediaMeta | None = None
    thumb_path: Path | None = None


@dataclass(frozen=True, slots=True)
class CarouselResult:
    items: list[CarouselItem]
    audio_path: Path | None = None
    audio_duration: int = 0
    title: str | None = None
    description: str | None = None
    resolved_url: str = ""


DownloadResult = VideoResult | AudioResult | CarouselResult


def is_shortlink_url(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return host in SHORTLINK_HOSTS


def is_tiktok_url(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return "tiktok.com" in host


def is_tiktok_photo_url(url: str) -> bool:
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    return ("tiktok.com" in host) and ("/photo/" in parsed.path.lower())


def is_instagram_post_url(url: str) -> bool:
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    path = parsed.path.lower()
    return ("instagram.com" in host) and ("/p/" in path)


def detect_platform(url: str) -> str:
    host = (urlparse(url).hostname or "").lower()
    if "youtube.com" in host or host == "youtu.be":
        return "youtube"
    if "tiktok.com" in host:
        return "tiktok"
    if "instagram.com" in host or "instagr.am" in host:
        return "instagram"
    if "x.com" in host or "twitter.com" in host:
        return "twitter"
    if "reddit.com" in host or "redd.it" in host:
        return "reddit"
    return host or "unknown"


def is_no_video_error(stderr: str) -> bool:
    low = stderr.lower()
    markers = (
        "there is no video in this post",
        "no video formats found",
        "this post does not contain a video",
    )
    return any(m in low for m in markers)


def classify_ytdlp_error(stderr: str, cookie_filename: str = "default.txt") -> DownloadError:
    low = stderr.lower()
    if any(
        k in low
        for k in (
            "sign in to confirm",
            "login required",
            "cookies",
            "rate-limit reached or login required",
            "requested content is not available, rate-limit",
            "confirm your age",
            "log in to view",
        )
    ):
        return DownloadError(
            "Площадка запросила авторизацию для этой ссылки.",
            owner_hint=f"Положи Netscape cookies в cookies/{cookie_filename} на сервере.",
        )
    if any(
        k in low
        for k in (
            "private video",
            "video unavailable",
            "this video is unavailable",
            "has been removed",
            "not found",
            "404",
            "deleted",
        )
    ):
        return DownloadError("Видео недоступно, удалено или закрыто настройками приватности.")
    if "unsupported url" in low:
        return DownloadError("Эта ссылка не поддерживается.")
    if any(k in low for k in ("geo-restricted", "not available in your country")):
        return DownloadError("Видео недоступно в регионе сервера.")
    if "file is larger than max-filesize" in low:
        return DownloadError("Файл оказался больше допустимого лимита размера.")
    return DownloadError("Не удалось скачать по этой ссылке. Попробуй чуть позже или проверь URL.")


def classify_carousel_files(files: list[Path]) -> tuple[list[tuple[str, Path]], list[Path]]:
    """Return unified ordered visual items [('photo'|'video', Path), ...] and audio files."""
    sorted_files = sorted(files, key=lambda p: p.name.lower())
    visuals: list[tuple[str, Path]] = []
    audios: list[Path] = []
    for path in sorted_files:
        if not path.is_file() or path.stat().st_size == 0:
            continue
        ext = path.suffix.lower()
        if ext in IMAGE_EXTS:
            visuals.append(("photo", path))
        elif ext in VIDEO_EXTS:
            visuals.append(("video", path))
        elif ext in AUDIO_EXTS:
            audios.append(path)
    return visuals, audios


def sort_carousel_files(files: list[Path]) -> tuple[list[Path], list[Path], list[Path]]:
    """Split downloaded gallery files into sorted (images, videos, audios)."""
    visuals, audios = classify_carousel_files(files)
    images = [p for kind, p in visuals if kind == "photo"]
    videos = [p for kind, p in visuals if kind == "video"]
    return images, videos, audios


def _extract_gallery_caption(gallery_dir: Path) -> tuple[str | None, str | None]:
    """Read title/description from gallery-dl --write-metadata JSON sidecars if present."""
    for meta_file in sorted(gallery_dir.rglob("*.json")):
        try:
            data = json.loads(meta_file.read_text(encoding="utf-8", errors="replace"))
        except Exception:
            continue
        if not isinstance(data, dict):
            continue
        desc = data.get("description") or data.get("caption") or data.get("desc")
        title = data.get("title")
        clean_desc = str(desc).strip() if isinstance(desc, str) and desc.strip() else None
        clean_title = str(title).strip() if isinstance(title, str) and title.strip() else None
        if clean_desc or clean_title:
            return clean_title, clean_desc
    return None, None


async def resolve_url(url: str) -> str:
    if not is_shortlink_url(url):
        return url
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        )
    }
    try:
        async with asyncio.timeout(8.0):
            async with httpx.AsyncClient(
                follow_redirects=True,
                timeout=8.0,
                headers=headers,
            ) as client:
                async with client.stream("GET", url) as resp:
                    resolved = str(resp.url)
                    return resolved if resolved.startswith(("http://", "https://")) else url
    except Exception:
        return url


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


class Downloader:
    def __init__(self, settings: Settings, cookies: CookieStore) -> None:
        self._settings = settings
        self._cookies = cookies
        self._cache_dir = settings.data_dir / "ytdlp_cache"
        self._probe_cache: OrderedDict[tuple[str, str], tuple[float, dict[str, Any]]] = (
            OrderedDict()
        )

    def _get_cached_probe(self, url: str, cookie_name: str) -> dict[str, Any] | None:
        key = (url, cookie_name)
        item = self._probe_cache.get(key)
        if item is None:
            return None
        ts, data = item
        if (time.monotonic() - ts) > PROBE_CACHE_TTL_SEC:
            self._probe_cache.pop(key, None)
            return None
        self._probe_cache.move_to_end(key)
        return data

    def _set_cached_probe(self, url: str, cookie_name: str, data: dict[str, Any]) -> None:
        key = (url, cookie_name)
        self._probe_cache[key] = (time.monotonic(), data)
        self._probe_cache.move_to_end(key)
        while len(self._probe_cache) > PROBE_CACHE_MAX_ITEMS:
            self._probe_cache.popitem(last=False)

    def _evict_cached_probe(self, url: str, cookie_name: str) -> None:
        self._probe_cache.pop((url, cookie_name), None)

    def _prepare_cookie_copy(self, url: str, workdir: Path) -> tuple[Path | None, str]:
        """Copy read-only cookie file into job workdir so yt-dlp can safely write back."""
        src = self._cookies.resolve_for_url(url)
        if src is None:
            return None, ""
        dst = workdir / "cookies.txt"
        try:
            shutil.copy2(src, dst)
            return dst, src.name
        except OSError as exc:
            logger.warning("Could not copy cookie file %s: %s", src.name, exc)
            return None, ""

    async def _run_cmd(self, cmd: list[str], timeout: int | None = None) -> tuple[int, str, str]:
        limit = timeout or self._settings.download_timeout_sec
        kwargs: dict[str, Any] = {
            "stdout": asyncio.subprocess.PIPE,
            "stderr": asyncio.subprocess.PIPE,
        }
        if os.name == "posix":
            kwargs["start_new_session"] = True

        proc = await asyncio.create_subprocess_exec(*cmd, **kwargs)
        try:
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=limit)
        except TimeoutError as exc:
            _kill_process_tree(proc)
            await proc.communicate()
            raise DownloadError(
                "Загрузка заняла слишком много времени и была отменена. Попробуй ещё раз."
            ) from exc
        except asyncio.CancelledError:
            _kill_process_tree(proc)
            await proc.communicate()
            raise
        return (
            proc.returncode or 0,
            stdout.decode("utf-8", errors="replace"),
            stderr.decode("utf-8", errors="replace"),
        )

    def _base_ytdlp_cmd(self, cookie_copy: Path | None) -> list[str]:
        self._cache_dir.mkdir(parents=True, exist_ok=True)
        cmd = [
            "yt-dlp",
            "--force-ipv4",
            "--no-playlist",
            "--playlist-items",
            "1",
            "--no-warnings",
            "--js-runtimes",
            "deno",
            "--extractor-args",
            "youtube:skip=hls,translated_subs",
            "--cache-dir",
            str(self._cache_dir),
        ]
        if cookie_copy is not None:
            cmd.extend(["--cookies", str(cookie_copy)])
        return cmd

    async def _probe_ytdlp(
        self,
        url: str,
        cookie_copy: Path | None,
        cookie_name: str,
        bypass_cache: bool = False,
    ) -> tuple[dict[str, Any] | None, str, bool]:
        if not bypass_cache:
            cached = self._get_cached_probe(url, cookie_name)
            if cached is not None:
                return cached, "", True

        cmd = [*self._base_ytdlp_cmd(cookie_copy), "--dump-single-json", "--no-download", url]
        rc, stdout, stderr = await self._run_cmd(cmd, timeout=45)
        if rc != 0:
            return None, stderr, False
        try:
            data = json.loads(stdout)
            if isinstance(data, dict):
                self._set_cached_probe(url, cookie_name, data)
            return data, stderr, False
        except json.JSONDecodeError:
            return None, stderr, False

    async def download(
        self,
        request: ParsedRequest,
        workdir: Path,
        on_status: StatusCallback | None = None,
    ) -> DownloadResult:
        t_start = time.perf_counter()
        url = await resolve_url(request.url)
        resolve_ms = int((time.perf_counter() - t_start) * 1000)
        platform = detect_platform(url)
        cookie_copy, cookie_name = self._prepare_cookie_copy(url, workdir)

        if request.audio_only:
            return await self._download_audio(
                url, request, workdir, cookie_copy, cookie_name, on_status, resolve_ms, platform
            )

        if is_tiktok_photo_url(url):
            return await self._download_carousel(
                url, workdir, cookie_copy, on_status, want_tiktok_audio=True
            )

        # Single-pass gallery-dl for Instagram /p/ without trim/quality overrides
        if is_instagram_post_url(url) and request.trim is None and request.requested_height is None:
            try:
                return await self._download_carousel(url, workdir, cookie_copy, on_status)
            except DownloadError:
                pass

        t_probe = time.perf_counter()
        info, stderr, cache_hit = await self._probe_ytdlp(url, cookie_copy, cookie_name)
        probe_ms = int((time.perf_counter() - t_probe) * 1000)

        if info is None:
            if request.trim is None and (
                is_no_video_error(stderr) or "unsupported url" in stderr.lower()
            ):
                try:
                    return await self._download_carousel(url, workdir, cookie_copy, on_status)
                except DownloadError:
                    pass
            raise classify_ytdlp_error(stderr, self._cookies.expected_filename_for_url(url))

        if info.get("is_live") is True:
            raise DownloadError("Прямые трансляции не поддерживаются.")

        entries = info.get("entries")
        if isinstance(entries, list) and len(entries) > 1 and request.trim is None:
            return await self._download_carousel(url, workdir, cookie_copy, on_status)
        if isinstance(entries, list) and len(entries) == 1 and isinstance(entries[0], dict):
            info = entries[0]

        # TikTok slideshow served under /video/ URL (yt-dlp returns audio-only, no video formats)
        raw_formats = parse_raw_formats(info)
        if (
            is_tiktok_url(url)
            and request.trim is None
            and not any(f.has_video for f in raw_formats)
        ):
            try:
                return await self._download_carousel(
                    url, workdir, cookie_copy, on_status, want_tiktok_audio=True
                )
            except DownloadError:
                pass

        return await self._download_video(
            url=url,
            info=info,
            raw_formats=raw_formats,
            request=request,
            workdir=workdir,
            cookie_copy=cookie_copy,
            cookie_name=cookie_name,
            cache_hit=cache_hit,
            on_status=on_status,
            resolve_ms=resolve_ms,
            probe_ms=probe_ms,
            platform=platform,
            t_start=t_start,
        )

    async def _download_video(
        self,
        url: str,
        info: dict[str, Any],
        raw_formats: list[Any],
        request: ParsedRequest,
        workdir: Path,
        cookie_copy: Path | None,
        cookie_name: str,
        cache_hit: bool,
        on_status: StatusCallback | None,
        resolve_ms: int,
        probe_ms: int,
        platform: str,
        t_start: float,
    ) -> VideoResult:
        duration_sec = float(info["duration"]) if info.get("duration") else None
        title = str(info.get("title") or "").strip() or None
        description = str(info.get("description") or "").strip() or None

        selection = select_quality(
            formats=raw_formats,
            duration_sec=duration_sec,
            settings=self._settings,
            trim=request.trim,
            requested_height=request.requested_height,
        )
        if selection.error_message or selection.chosen is None:
            raise DownloadError(selection.error_message or "Не удалось выбрать качество видео.")

        chosen = selection.chosen
        if on_status is not None:
            size_hint = (
                f" (~{chosen.estimated_bytes / MIB:.1f} МБ)"
                if chosen.estimated_bytes is not None
                else ""
            )
            if request.trim is not None:
                await on_status(
                    f"✂️ Скачиваю {chosen.height}p ({request.trim.format_label()}){size_hint}..."
                )
            else:
                await on_status(f"⬇️ Скачиваю {chosen.height}p{size_hint}...")

        info_json_path = workdir / "info.json"
        info_json_path.write_text(json.dumps(info, ensure_ascii=False), encoding="utf-8")

        raw_template = str(workdir / "raw.%(ext)s")
        use_sections = request.trim is not None and (duration_sec is None or duration_sec > 60)

        t_dl = time.perf_counter()
        raw_path, already_trimmed = await self._fetch_video_file(
            url=url,
            info_json_path=info_json_path,
            format_spec=chosen.format_spec,
            out_template=raw_template,
            workdir=workdir,
            cookie_copy=cookie_copy,
            cookie_name=cookie_name,
            cache_hit=cache_hit,
            trim=request.trim,
            use_sections=use_sections,
            duration_sec=duration_sec,
        )
        download_ms = int((time.perf_counter() - t_dl) * 1000)

        final_path = workdir / "final.mp4"
        max_bytes = (
            self._settings.manual_1080p_max_bytes
            if request.requested_height == 1080
            else self._settings.hard_max_bytes
        )

        t_ff = time.perf_counter()
        try:
            _, meta, ffmpeg_mode = await ensure_telegram_mp4(
                src_path=raw_path,
                out_path=final_path,
                max_bytes=max_bytes,
                trim=None if already_trimmed else request.trim,
                target_max_height=chosen.target_max_height,
                timeout=self._settings.download_timeout_sec,
            )
        except MediaError as exc:
            raise DownloadError(str(exc)) from exc
        ffmpeg_ms = int((time.perf_counter() - t_ff) * 1000)

        # Guard actual duration when probe duration was unknown
        if (
            request.trim is None
            and duration_sec is None
            and meta.duration > self._settings.max_duration_sec
        ):
            raise DownloadError(
                f"Видео длится {format_seconds(meta.duration)} — "
                f"лимит {self._settings.max_duration_sec // 60} мин."
            )

        t_thumb = time.perf_counter()
        thumb_path = await make_thumbnail(final_path, workdir / "thumb.jpg", meta.duration)
        thumb_ms = int((time.perf_counter() - t_thumb) * 1000)
        total_ms = int((time.perf_counter() - t_start) * 1000)

        logger.info(
            "download_done platform=%s cache_hit=%s resolve_ms=%d probe_ms=%d "
            "download_ms=%d ffmpeg_ms=%d ffmpeg_mode=%s thumb_ms=%d total_ms=%d size_mb=%.2f",
            platform,
            cache_hit,
            resolve_ms,
            probe_ms,
            download_ms,
            ffmpeg_ms,
            ffmpeg_mode,
            thumb_ms,
            total_ms,
            meta.size_bytes / MIB,
        )

        return VideoResult(
            path=final_path,
            meta=meta,
            thumb_path=thumb_path,
            chosen_height=chosen.height,
            alternatives=selection.alternatives,
            title=title,
            description=description,
            resolved_url=url,
        )

    async def _fetch_video_file(
        self,
        url: str,
        info_json_path: Path,
        format_spec: str,
        out_template: str,
        workdir: Path,
        cookie_copy: Path | None,
        cookie_name: str,
        cache_hit: bool,
        trim: Any,
        use_sections: bool,
        duration_sec: float | None,
    ) -> tuple[Path, bool]:
        common = [
            *self._base_ytdlp_cmd(cookie_copy),
            "-f",
            format_spec,
            "--concurrent-fragments",
            "4",
            "--max-filesize",
            RAW_MAX_FILESIZE,
            "--merge-output-format",
            "mp4",
            "-o",
            out_template,
        ]

        if use_sections and trim is not None:
            section = f"*{trim.start:.2f}-{trim.end:.2f}"
            section_args = [
                "--download-sections",
                section,
                "--force-keyframes-at-cuts",
                "--downloader-args",
                "ffmpeg_o:-threads 1",
            ]
            # Try fast --load-info-json first
            cmd = [*common, *section_args, "--load-info-json", str(info_json_path)]
            rc, _, stderr = await self._run_cmd(cmd)
            downloaded = self._find_downloaded_file(workdir, "raw.")
            if rc == 0 and downloaded is not None:
                return downloaded, True

            # If cached info expired, retry once with direct URL
            if cache_hit:
                self._evict_cached_probe(url, cookie_name)
                cmd_direct = [*common, *section_args, url]
                rc, _, stderr = await self._run_cmd(cmd_direct)
                downloaded = self._find_downloaded_file(workdir, "raw.")
                if rc == 0 and downloaded is not None:
                    return downloaded, True

            if duration_sec is None or duration_sec > self._settings.max_duration_sec:
                raise classify_ytdlp_error(stderr, self._cookies.expected_filename_for_url(url))
            logger.info("--download-sections failed, retrying full download + local ffmpeg trim")

        # Fast path: --load-info-json skips re-extraction and Deno JS solving completely
        cmd_fast = [*common, "--load-info-json", str(info_json_path)]
        rc, _, stderr = await self._run_cmd(cmd_fast)
        downloaded = self._find_downloaded_file(workdir, "raw.")
        if rc == 0 and downloaded is not None:
            return downloaded, False

        # Fallback: direct URL (e.g. if stream URL in cached JSON expired)
        if cache_hit:
            self._evict_cached_probe(url, cookie_name)
        logger.info("--load-info-json failed (rc=%d), retrying with direct URL", rc)
        cmd_direct = [*common, url]
        rc, _, stderr = await self._run_cmd(cmd_direct)
        downloaded = self._find_downloaded_file(workdir, "raw.")
        if rc != 0 or downloaded is None:
            raise classify_ytdlp_error(stderr, self._cookies.expected_filename_for_url(url))
        return downloaded, False

    async def _download_audio(
        self,
        url: str,
        request: ParsedRequest,
        workdir: Path,
        cookie_copy: Path | None,
        cookie_name: str,
        on_status: StatusCallback | None,
        resolve_ms: int,
        platform: str,
    ) -> AudioResult:
        t_start = time.perf_counter()
        info, stderr, cache_hit = await self._probe_ytdlp(url, cookie_copy, cookie_name)
        probe_ms = int((time.perf_counter() - t_start) * 1000)
        if info is None:
            raise classify_ytdlp_error(stderr, self._cookies.expected_filename_for_url(url))

        if info.get("is_live") is True:
            raise DownloadError("Прямые трансляции не поддерживаются.")
        entries = info.get("entries")
        if isinstance(entries, list) and entries and isinstance(entries[0], dict):
            info = entries[0]

        duration_sec = float(info["duration"]) if info.get("duration") else None
        title = str(info.get("title") or "").strip() or None
        performer = str(info.get("uploader") or info.get("artist") or "").strip() or None

        if request.trim is not None:
            if request.trim.duration > self._settings.audio_max_duration_sec:
                raise DownloadError(
                    f"Фрагмент аудио длиннее {self._settings.audio_max_duration_sec // 60} мин."
                )
        elif duration_sec is not None and duration_sec > self._settings.audio_max_duration_sec:
            raise DownloadError(
                f"Аудио длится {format_seconds(duration_sec)} — "
                f"лимит {self._settings.audio_max_duration_sec // 60} мин."
            )

        if on_status is not None:
            await on_status("🎵 Скачиваю аудио...")

        info_json_path = workdir / "info.json"
        info_json_path.write_text(json.dumps(info, ensure_ascii=False), encoding="utf-8")

        out_template = str(workdir / "audio_raw.%(ext)s")
        common = [
            *self._base_ytdlp_cmd(cookie_copy),
            "-f",
            "bestaudio/best",
            "--concurrent-fragments",
            "4",
            "--max-filesize",
            RAW_MAX_FILESIZE,
            "-o",
            out_template,
        ]
        already_trimmed = False
        if request.trim is not None and (duration_sec is None or duration_sec > 90):
            section = f"*{request.trim.start:.2f}-{request.trim.end:.2f}"
            common.extend(["--download-sections", section])
            already_trimmed = True

        t_dl = time.perf_counter()
        rc, _, err = await self._run_cmd([*common, "--load-info-json", str(info_json_path)])
        raw_audio = self._find_downloaded_file(workdir, "audio_raw.")
        if rc != 0 or raw_audio is None:
            if cache_hit:
                self._evict_cached_probe(url, cookie_name)
            rc, _, err = await self._run_cmd([*common, url])
            raw_audio = self._find_downloaded_file(workdir, "audio_raw.")
        if rc != 0 or raw_audio is None:
            raise classify_ytdlp_error(err, self._cookies.expected_filename_for_url(url))
        download_ms = int((time.perf_counter() - t_dl) * 1000)

        mp3_path = workdir / "audio.mp3"
        try:
            await extract_audio_mp3(
                src_path=raw_audio,
                out_path=mp3_path,
                max_bytes=self._settings.audio_max_bytes,
                trim=None if already_trimmed else request.trim,
                timeout=self._settings.download_timeout_sec,
            )
            meta = await probe_media(mp3_path)
        except MediaError as exc:
            raise DownloadError(str(exc)) from exc

        logger.info(
            "audio_done platform=%s cache_hit=%s resolve_ms=%d probe_ms=%d "
            "download_ms=%d size_mb=%.2f",
            platform,
            cache_hit,
            resolve_ms,
            probe_ms,
            download_ms,
            meta.size_bytes / MIB,
        )

        return AudioResult(
            path=mp3_path,
            duration=int(round(meta.duration)),
            title=title,
            performer=performer,
        )

    async def _download_carousel(
        self,
        url: str,
        workdir: Path,
        cookie_copy: Path | None,
        on_status: StatusCallback | None,
        want_tiktok_audio: bool = False,
    ) -> CarouselResult:
        if on_status is not None:
            await on_status("🖼️ Скачиваю фото/карусель...")

        gallery_dir = workdir / "gallery"
        gallery_dir.mkdir(parents=True, exist_ok=True)
        cmd = [
            "gallery-dl",
            "--directory",
            str(gallery_dir),
            "--range",
            "1-25",
            "--no-mtime",
            "--write-metadata",
            "-o",
            "filename={num:>03}_{filename}.{extension}",
        ]
        if cookie_copy is not None:
            cmd.extend(["--cookies", str(cookie_copy)])
        cmd.append(url)

        rc, _, stderr = await self._run_cmd(cmd, timeout=90)
        all_files = [p for p in gallery_dir.rglob("*") if p.is_file()]
        visuals, audios = classify_carousel_files(all_files)
        title, description = _extract_gallery_caption(gallery_dir)

        if not visuals:
            if rc != 0:
                raise classify_ytdlp_error(stderr, self._cookies.expected_filename_for_url(url))
            raise DownloadError("Не удалось найти фото или видео по этой ссылке.")

        items: list[CarouselItem] = []
        norm_dir = workdir / "normalized"
        norm_dir.mkdir(parents=True, exist_ok=True)

        for idx, (kind, src_path) in enumerate(visuals[:20]):
            if kind == "photo":
                out_jpg = norm_dir / f"item_{idx:02d}.jpg"
                try:
                    await normalize_photo_for_telegram(src_path, out_jpg)
                    items.append(CarouselItem(kind="photo", path=out_jpg))
                except Exception as exc:
                    logger.warning("Skipping unreadable carousel image %s: %s", src_path.name, exc)
            else:
                out_mp4 = norm_dir / f"item_{idx:02d}.mp4"
                try:
                    _, meta, _ = await ensure_telegram_mp4(
                        src_path=src_path,
                        out_path=out_mp4,
                        max_bytes=self._settings.hard_max_bytes,
                        timeout=self._settings.download_timeout_sec,
                    )
                    thumb_file = norm_dir / f"thumb_{idx:02d}.jpg"
                    thumb = await make_thumbnail(out_mp4, thumb_file, meta.duration)
                    items.append(
                        CarouselItem(kind="video", path=out_mp4, meta=meta, thumb_path=thumb)
                    )
                except Exception as exc:
                    logger.warning("Skipping failed carousel video %s: %s", src_path.name, exc)

        if not items:
            raise DownloadError("Не удалось подготовить файлы из карусели для отправки.")

        audio_path: Path | None = None
        audio_duration = 0
        if audios:
            mp3_out = norm_dir / "soundtrack.mp3"
            try:
                await extract_audio_mp3(audios[0], mp3_out, self._settings.audio_max_bytes)
                ameta = await probe_media(mp3_out)
                audio_path = mp3_out
                audio_duration = int(round(ameta.duration))
            except Exception:
                audio_path = None
        elif want_tiktok_audio:
            audio_path, audio_duration = await self._try_tiktok_slideshow_audio(
                url, norm_dir, cookie_copy
            )

        return CarouselResult(
            items=items,
            audio_path=audio_path,
            audio_duration=audio_duration,
            title=title,
            description=description,
            resolved_url=url,
        )

    async def _try_tiktok_slideshow_audio(
        self,
        url: str,
        out_dir: Path,
        cookie_copy: Path | None,
    ) -> tuple[Path | None, int]:
        raw_tpl = str(out_dir / "tt_audio.%(ext)s")
        cmd = [*self._base_ytdlp_cmd(cookie_copy), "-f", "bestaudio/best", "-o", raw_tpl, url]
        try:
            rc, _, _ = await self._run_cmd(cmd, timeout=20)
            raw = self._find_downloaded_file(out_dir, "tt_audio.")
            if rc != 0 or raw is None:
                return None, 0
            mp3_out = out_dir / "soundtrack.mp3"
            await extract_audio_mp3(raw, mp3_out, self._settings.audio_max_bytes, timeout=20)
            meta = await probe_media(mp3_out)
            return mp3_out, int(round(meta.duration))
        except Exception:
            return None, 0

    @staticmethod
    def _find_downloaded_file(directory: Path, prefix: str) -> Path | None:
        candidates = [
            p
            for p in directory.iterdir()
            if p.is_file()
            and p.name.startswith(prefix)
            and not p.name.endswith(".part")
            and p.stat().st_size > 0
        ]
        if not candidates:
            return None
        return max(candidates, key=lambda p: p.stat().st_size)
