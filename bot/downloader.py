"""Async yt-dlp + gallery-dl download orchestrator with Russian error mapping."""

from __future__ import annotations

import asyncio
import json
import logging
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


DownloadResult = VideoResult | AudioResult | CarouselResult


def is_shortlink_url(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return host in SHORTLINK_HOSTS


def is_tiktok_photo_url(url: str) -> bool:
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    return ("tiktok.com" in host) and ("/photo/" in parsed.path.lower())


def is_instagram_post_url(url: str) -> bool:
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    path = parsed.path.lower()
    return ("instagram.com" in host) and ("/p/" in path)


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


def sort_carousel_files(files: list[Path]) -> tuple[list[Path], list[Path], list[Path]]:
    """Split downloaded gallery files into sorted (images, videos, audios)."""
    sorted_files = sorted(files, key=lambda p: p.name.lower())
    images: list[Path] = []
    videos: list[Path] = []
    audios: list[Path] = []
    for path in sorted_files:
        if not path.is_file() or path.stat().st_size == 0:
            continue
        ext = path.suffix.lower()
        if ext in IMAGE_EXTS:
            images.append(path)
        elif ext in VIDEO_EXTS:
            videos.append(path)
        elif ext in AUDIO_EXTS:
            audios.append(path)
    return images, videos, audios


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
        async with httpx.AsyncClient(
            follow_redirects=True,
            timeout=8.0,
            headers=headers,
        ) as client:
            resp = await client.get(url)
            resolved = str(resp.url)
            return resolved if resolved.startswith(("http://", "https://")) else url
    except Exception:
        return url


class Downloader:
    def __init__(self, settings: Settings, cookies: CookieStore) -> None:
        self._settings = settings
        self._cookies = cookies

    async def _run_cmd(self, cmd: list[str], timeout: int | None = None) -> tuple[int, str, str]:
        limit = timeout or self._settings.download_timeout_sec
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=limit)
        except TimeoutError as exc:
            proc.kill()
            await proc.communicate()
            raise DownloadError(
                "Загрузка заняла слишком много времени и была отменена. Попробуй ещё раз."
            ) from exc
        return (
            proc.returncode or 0,
            stdout.decode("utf-8", errors="replace"),
            stderr.decode("utf-8", errors="replace"),
        )

    def _base_ytdlp_cmd(self, url: str) -> list[str]:
        cmd = [
            "yt-dlp",
            "--force-ipv4",
            "--no-playlist",
            "--no-warnings",
            "--js-runtimes",
            "deno",
        ]
        cookie_file = self._cookies.resolve_for_url(url)
        if cookie_file is not None:
            cmd.extend(["--cookies", str(cookie_file)])
        return cmd

    async def _probe_ytdlp(self, url: str) -> tuple[dict[str, Any] | None, str]:
        cmd = [*self._base_ytdlp_cmd(url), "--dump-single-json", "--no-download", url]
        rc, stdout, stderr = await self._run_cmd(cmd, timeout=45)
        if rc != 0:
            return None, stderr
        try:
            data = json.loads(stdout)
            return data, stderr
        except json.JSONDecodeError:
            return None, stderr

    async def _probe_gallery_has_photos_or_multi(self, url: str) -> bool:
        cmd = ["gallery-dl", "--dump-json", "--range", "1-5", url]
        cookie_file = self._cookies.resolve_for_url(url)
        if cookie_file is not None:
            cmd.extend(["--cookies", str(cookie_file)])
        try:
            rc, stdout, _ = await self._run_cmd(cmd, timeout=15)
        except DownloadError:
            return False
        if rc != 0 or not stdout.strip():
            return False
        try:
            entries = json.loads(stdout)
        except json.JSONDecodeError:
            return False

        media_count = 0
        for entry in entries:
            if not isinstance(entry, list) or len(entry) < 2:
                continue
            code = entry[0]
            if code == 3:  # gallery-dl file URL entry
                media_count += 1
                meta = entry[2] if len(entry) > 2 and isinstance(entry[2], dict) else {}
                ext = f".{str(meta.get('extension') or '').lower()}"
                if ext in IMAGE_EXTS:
                    return True
        return media_count > 1

    async def download(
        self,
        request: ParsedRequest,
        workdir: Path,
        on_status: StatusCallback | None = None,
    ) -> DownloadResult:
        url = await resolve_url(request.url)

        if request.audio_only:
            return await self._download_audio(url, request, workdir, on_status)

        if is_tiktok_photo_url(url):
            return await self._download_carousel(url, workdir, on_status, want_tiktok_audio=True)

        if is_instagram_post_url(url) and request.trim is None and request.requested_height is None:
            if await self._probe_gallery_has_photos_or_multi(url):
                return await self._download_carousel(url, workdir, on_status)

        info, stderr = await self._probe_ytdlp(url)
        if info is None:
            if request.trim is None and (
                is_no_video_error(stderr) or "unsupported url" in stderr.lower()
            ):
                try:
                    return await self._download_carousel(url, workdir, on_status)
                except DownloadError:
                    pass
            raise classify_ytdlp_error(stderr, self._cookies.expected_filename_for_url(url))

        # Multi-entry playlist/carousel returned by yt-dlp (e.g. IG multi-video post)
        entries = info.get("entries")
        if isinstance(entries, list) and len(entries) > 1 and request.trim is None:
            return await self._download_carousel(url, workdir, on_status)
        if isinstance(entries, list) and len(entries) == 1 and isinstance(entries[0], dict):
            info = entries[0]

        return await self._download_video(url, info, request, workdir, on_status)

    async def _download_video(
        self,
        url: str,
        info: dict[str, Any],
        request: ParsedRequest,
        workdir: Path,
        on_status: StatusCallback | None,
    ) -> VideoResult:
        duration_sec = float(info["duration"]) if info.get("duration") else None
        title = str(info.get("title") or "").strip() or None
        formats = parse_raw_formats(info)

        selection = select_quality(
            formats=formats,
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

        raw_template = str(workdir / "raw.%(ext)s")
        use_sections = (
            request.trim is not None
            and (duration_sec is None or duration_sec > 60)
        )

        raw_path, already_trimmed = await self._fetch_video_file(
            url=url,
            format_spec=chosen.format_spec,
            out_template=raw_template,
            workdir=workdir,
            trim=request.trim,
            use_sections=use_sections,
            duration_sec=duration_sec,
        )

        final_path = workdir / "final.mp4"
        max_bytes = (
            self._settings.manual_1080p_max_bytes
            if request.requested_height == 1080
            else self._settings.hard_max_bytes
        )

        try:
            await ensure_telegram_mp4(
                src_path=raw_path,
                out_path=final_path,
                max_bytes=max_bytes,
                trim=None if already_trimmed else request.trim,
                force_reencode=chosen.needs_transcode,
                timeout=self._settings.download_timeout_sec,
            )
            meta = await probe_media(final_path)
            thumb_path = await make_thumbnail(final_path, workdir / "thumb.jpg", meta.duration)
        except MediaError as exc:
            raise DownloadError(str(exc)) from exc

        return VideoResult(
            path=final_path,
            meta=meta,
            thumb_path=thumb_path,
            chosen_height=chosen.height,
            alternatives=selection.alternatives,
            title=title,
        )

    async def _fetch_video_file(
        self,
        url: str,
        format_spec: str,
        out_template: str,
        workdir: Path,
        trim: Any,
        use_sections: bool,
        duration_sec: float | None,
    ) -> tuple[Path, bool]:
        base_cmd = [
            *self._base_ytdlp_cmd(url),
            "-f",
            format_spec,
            "--merge-output-format",
            "mp4",
            "-o",
            out_template,
        ]

        if use_sections and trim is not None:
            section = f"*{trim.start:.2f}-{trim.end:.2f}"
            cmd = [*base_cmd, "--download-sections", section, "--force-keyframes-at-cuts", url]
            rc, _, stderr = await self._run_cmd(cmd)
            downloaded = self._find_downloaded_file(workdir, "raw.")
            if rc == 0 and downloaded is not None:
                return downloaded, True
            if duration_sec is not None and duration_sec > self._settings.max_duration_sec:
                raise classify_ytdlp_error(stderr, self._cookies.expected_filename_for_url(url))
            logger.info("--download-sections failed, retrying full download + local ffmpeg trim")

        cmd = [*base_cmd, url]
        rc, _, stderr = await self._run_cmd(cmd)
        downloaded = self._find_downloaded_file(workdir, "raw.")
        if rc != 0 or downloaded is None:
            raise classify_ytdlp_error(stderr, self._cookies.expected_filename_for_url(url))
        return downloaded, False

    async def _download_audio(
        self,
        url: str,
        request: ParsedRequest,
        workdir: Path,
        on_status: StatusCallback | None,
    ) -> AudioResult:
        info, stderr = await self._probe_ytdlp(url)
        if info is None:
            raise classify_ytdlp_error(stderr, self._cookies.expected_filename_for_url(url))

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

        out_template = str(workdir / "audio_raw.%(ext)s")
        cmd = [*self._base_ytdlp_cmd(url), "-f", "bestaudio/best", "-o", out_template]
        already_trimmed = False
        if request.trim is not None and (duration_sec is None or duration_sec > 90):
            section = f"*{request.trim.start:.2f}-{request.trim.end:.2f}"
            cmd.extend(["--download-sections", section])
            already_trimmed = True
        cmd.append(url)

        rc, _, err = await self._run_cmd(cmd)
        raw_audio = self._find_downloaded_file(workdir, "audio_raw.")
        if rc != 0 or raw_audio is None:
            raise classify_ytdlp_error(err, self._cookies.expected_filename_for_url(url))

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
            "1-20",
            "--no-mtime",
        ]
        cookie_file = self._cookies.resolve_for_url(url)
        if cookie_file is not None:
            cmd.extend(["--cookies", str(cookie_file)])
        cmd.append(url)

        rc, _, stderr = await self._run_cmd(cmd, timeout=90)
        all_files = [p for p in gallery_dir.rglob("*") if p.is_file()]
        images, videos, audios = sort_carousel_files(all_files)

        if not images and not videos:
            if rc != 0:
                raise classify_ytdlp_error(stderr, self._cookies.expected_filename_for_url(url))
            raise DownloadError("Не удалось найти фото или видео по этой ссылке.")

        items: list[CarouselItem] = []
        norm_dir = workdir / "normalized"
        norm_dir.mkdir(parents=True, exist_ok=True)

        for idx, img_path in enumerate(images):
            out_jpg = norm_dir / f"photo_{idx:02d}.jpg"
            try:
                await normalize_photo_for_telegram(img_path, out_jpg)
                items.append(CarouselItem(kind="photo", path=out_jpg))
            except Exception as exc:
                logger.warning("Skipping unreadable carousel image %s: %s", img_path.name, exc)

        for idx, vid_path in enumerate(videos):
            out_mp4 = norm_dir / f"video_{idx:02d}.mp4"
            try:
                await ensure_telegram_mp4(
                    src_path=vid_path,
                    out_path=out_mp4,
                    max_bytes=self._settings.hard_max_bytes,
                    timeout=self._settings.download_timeout_sec,
                )
                meta = await probe_media(out_mp4)
                thumb_file = norm_dir / f"thumb_{idx:02d}.jpg"
                thumb = await make_thumbnail(out_mp4, thumb_file, meta.duration)
                items.append(CarouselItem(kind="video", path=out_mp4, meta=meta, thumb_path=thumb))
            except Exception as exc:
                logger.warning("Skipping failed carousel video %s: %s", vid_path.name, exc)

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
            audio_path, audio_duration = await self._try_tiktok_slideshow_audio(url, norm_dir)

        return CarouselResult(items=items, audio_path=audio_path, audio_duration=audio_duration)

    async def _try_tiktok_slideshow_audio(self, url: str, out_dir: Path) -> tuple[Path | None, int]:
        raw_tpl = str(out_dir / "tt_audio.%(ext)s")
        cmd = [*self._base_ytdlp_cmd(url), "-f", "bestaudio/best", "-o", raw_tpl, url]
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
