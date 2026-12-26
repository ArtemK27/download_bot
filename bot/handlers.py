"""Telegram private-chat handlers for media downloads and quality callbacks."""

from __future__ import annotations

import logging
from pathlib import Path

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command
from aiogram.types import (
    CallbackQuery,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputMediaPhoto,
    InputMediaVideo,
    Message,
)

from bot.config import MIB, Settings
from bot.db import BotDatabase
from bot.downloader import (
    AudioResult,
    CarouselResult,
    Downloader,
    DownloadError,
    VideoResult,
)
from bot.parser import ParsedRequest, ParseError, TimeRange, parse_user_message
from bot.quality import QualityCandidate
from bot.queue import JobQueue

logger = logging.getLogger(__name__)

HELP_TEXT = (
    "Скинь ссылку на видео, Shorts, Reels, TikTok или фотокарусель — я сразу скачаю и пришлю.\n\n"
    "Как выбирается качество:\n"
    "• По умолчанию: 720p (если до 10 МБ), иначе 480p (до 30 МБ)\n"
    "• 1080p: по кнопке под видео или припиской 1080 (для роликов до 30 сек и 25 МБ)\n"
    "• Лимит: до 5 минут (для нарезки — до 2 минут даже из длинного видео)\n\n"
    "Модификаторы рядом со ссылкой (можно сочетать):\n"
    "• <code>ссылка 3-10</code> или <code>ссылка 1:05-1:20</code> — вырезать фрагмент\n"
    "• <code>ссылка 720</code> / <code>480</code> / <code>1080</code> — конкретное качество\n"
    "• <code>ссылка mp3</code> — только аудио"
)


async def _safe_edit(message: Message, text: str) -> None:
    try:
        await message.edit_text(text)
    except TelegramBadRequest:
        pass
    except Exception as exc:
        logger.debug("Status edit failed: %s", exc)


async def _safe_delete(message: Message) -> None:
    try:
        await message.delete()
    except Exception:
        pass


def _build_video_keyboard(
    token: str,
    alternatives: list[QualityCandidate],
) -> InlineKeyboardMarkup:
    row: list[InlineKeyboardButton] = []
    for cand in alternatives:
        size_part = f" ~{cand.estimated_bytes / MIB:.0f}МБ" if cand.estimated_bytes else ""
        row.append(
            InlineKeyboardButton(
                text=f"🎬 {cand.height}p{size_part}",
                callback_data=f"dl:{token}:{cand.height}",
            )
        )
    row.append(InlineKeyboardButton(text="🎵 MP3", callback_data=f"dl:{token}:mp3"))
    return InlineKeyboardMarkup(inline_keyboard=[row])


def build_download_router(
    settings: Settings,
    db: BotDatabase,
    downloader: Downloader,
    queue: JobQueue,
) -> Router:
    router = Router(name="download")

    @router.message(Command("start", "help"))
    async def cmd_help(message: Message) -> None:
        await message.answer(HELP_TEXT, parse_mode="HTML")

    async def _send_result(
        bot: Bot,
        chat_id: int,
        user_id: int,
        request: ParsedRequest,
        result: VideoResult | AudioResult | CarouselResult,
        status_msg: Message,
    ) -> None:
        await _safe_edit(status_msg, "⬆️ Отправляю...")

        if isinstance(result, VideoResult):
            token = await db.create_link_token(
                user_id=user_id,
                url=request.url,
                trim_start=request.trim.start if request.trim else None,
                trim_end=request.trim.end if request.trim else None,
            )
            kb = _build_video_keyboard(token, result.alternatives)
            thumb = FSInputFile(result.thumb_path) if result.thumb_path else None
            await bot.send_video(
                chat_id=chat_id,
                video=FSInputFile(result.path),
                width=result.meta.width or None,
                height=result.meta.height or None,
                duration=int(round(result.meta.duration)) or None,
                thumbnail=thumb,
                supports_streaming=True,
                reply_markup=kb,
            )
            return

        if isinstance(result, AudioResult):
            await bot.send_audio(
                chat_id=chat_id,
                audio=FSInputFile(result.path),
                duration=result.duration or None,
                title=result.title,
                performer=result.performer,
            )
            return

        # CarouselResult: send in chunks of 10 (Telegram album limit)
        items = result.items
        if len(items) == 1:
            only = items[0]
            if only.kind == "photo":
                await bot.send_photo(chat_id=chat_id, photo=FSInputFile(only.path))
            else:
                thumb = FSInputFile(only.thumb_path) if only.thumb_path else None
                await bot.send_video(
                    chat_id=chat_id,
                    video=FSInputFile(only.path),
                    width=only.meta.width if only.meta else None,
                    height=only.meta.height if only.meta else None,
                    duration=int(round(only.meta.duration)) if only.meta else None,
                    thumbnail=thumb,
                    supports_streaming=True,
                )
        else:
            for start in range(0, len(items), 10):
                chunk = items[start : start + 10]
                media_group: list[InputMediaPhoto | InputMediaVideo] = []
                for item in chunk:
                    if item.kind == "photo":
                        media_group.append(InputMediaPhoto(media=FSInputFile(item.path)))
                    else:
                        thumb = FSInputFile(item.thumb_path) if item.thumb_path else None
                        media_group.append(
                            InputMediaVideo(
                                media=FSInputFile(item.path),
                                width=item.meta.width if item.meta else None,
                                height=item.meta.height if item.meta else None,
                                duration=int(round(item.meta.duration)) if item.meta else None,
                                thumbnail=thumb,
                                supports_streaming=True,
                            )
                        )
                await bot.send_media_group(chat_id=chat_id, media=media_group)

        if result.audio_path is not None and Path(result.audio_path).is_file():
            await bot.send_audio(
                chat_id=chat_id,
                audio=FSInputFile(result.audio_path),
                duration=result.audio_duration or None,
                title=result.title or "Звук из слайдшоу",
            )

    async def _process_download(
        bot: Bot,
        chat_id: int,
        user_id: int,
        request: ParsedRequest,
    ) -> None:
        status_msg = await bot.send_message(chat_id=chat_id, text="⏳ Проверяю ссылку...")

        async def on_queued(pos: int) -> None:
            await _safe_edit(status_msg, f"⏳ В очереди (позиция {pos})...")

        async def on_status(text: str) -> None:
            await _safe_edit(status_msg, text)

        try:
            async with queue.acquire(on_queued=on_queued):
                with queue.job_workdir() as workdir:
                    result = await downloader.download(request, workdir, on_status=on_status)
                    await _send_result(bot, chat_id, user_id, request, result, status_msg)
            await _safe_delete(status_msg)
        except DownloadError as exc:
            text = f"❌ {exc.message}"
            if exc.owner_hint and user_id == settings.owner_user_id:
                text = f"{text}\n\n💡 {exc.owner_hint}"
            await _safe_edit(status_msg, text)
        except Exception as exc:
            logger.exception("Unexpected download failure for %s: %s", request.url, exc)
            await _safe_edit(
                status_msg,
                "❌ Непредвиденная ошибка при загрузке. Попробуй ещё раз чуть позже.",
            )

    @router.message(F.text | F.caption)
    async def handle_link_message(message: Message, bot: Bot) -> None:
        raw_text = (message.text or message.caption or "").strip()
        if not raw_text or raw_text.startswith("/"):
            return
        try:
            parsed = parse_user_message(raw_text)
        except ParseError as exc:
            await message.answer(f"❌ {exc}")
            return

        if parsed is None:
            await message.answer("Пришли ссылку на видео или фотокарусель. Подсказка: /help")
            return

        user = message.from_user
        if user is None:
            return
        await _process_download(bot, message.chat.id, user.id, parsed)

    @router.callback_query(F.data.startswith("dl:"))
    async def handle_quality_callback(callback: CallbackQuery, bot: Bot) -> None:
        parts = (callback.data or "").split(":")
        if len(parts) != 3:
            await callback.answer("Кнопка устарела.")
            return
        _, token, action = parts
        record = await db.get_link_token(token, settings.link_token_ttl_hours)
        if record is None:
            await callback.answer("Ссылка устарела — пришли её ещё раз.", show_alert=True)
            return

        user_id = callback.from_user.id
        if user_id != record.user_id and user_id != settings.owner_user_id:
            await callback.answer("Нет доступа к этой кнопке.", show_alert=True)
            return

        trim = (
            TimeRange(start=record.trim_start, end=record.trim_end)
            if record.trim_start is not None and record.trim_end is not None
            else None
        )

        if action == "mp3":
            request = ParsedRequest(url=record.url, trim=trim, audio_only=True)
            await callback.answer("Готовлю MP3...")
        elif action.isdigit() and int(action) in (360, 480, 720, 1080):
            request = ParsedRequest(url=record.url, trim=trim, requested_height=int(action))
            await callback.answer(f"Качаю {action}p...")
        else:
            await callback.answer("Неизвестный формат.")
            return

        chat_id = callback.message.chat.id if callback.message is not None else user_id
        await _process_download(bot, chat_id, user_id, request)

    return router
