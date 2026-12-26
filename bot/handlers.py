"""Telegram private-chat handlers for media downloads, /report, and quality callbacks."""

from __future__ import annotations

import logging
import time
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

from bot.captions import build_carousel_caption, build_video_caption, format_video_meta_line
from bot.config import MIB, Settings
from bot.db import BotDatabase
from bot.downloader import (
    AudioResult,
    CarouselItem,
    CarouselResult,
    Downloader,
    DownloadError,
    VideoResult,
)
from bot.parser import ParsedRequest, ParseError, TimeRange, parse_user_message
from bot.quality import QualityCandidate
from bot.queue import JobQueue

logger = logging.getLogger(__name__)

REPORT_CAPTION = "Спасибо, ваши слова важны для нас! Вот ответ от представителя:"

HELP_TEXT = (
    "<b>Как пользоваться</b>\n"
    "Просто пришли ссылку — YouTube, Shorts, TikTok, Instagram Reels/посты, X, Reddit и др.\n"
    "Бот сам скачает видео (или фотоальбом) и приложит описание из поста.\n\n"
    "<b>Что можно дописать к ссылке</b>\n"
    "• ✂️ <b>Вырезать фрагмент</b> (до 2 мин, работает даже для часовых видео):\n"
    "  <code>ссылка 3-10</code> или <code>ссылка 1:05-1:20</code>\n"
    "• 🎬 <b>Выбрать качество вручную:</b>\n"
    "  <code>ссылка 480</code> / <code>ссылка 720</code> / <code>ссылка 1080</code>\n"
    "• 🎵 <b>Скачать только звук (MP3):</b>\n"
    "  <code>ссылка mp3</code> или <code>ссылка аудио</code>\n"
    "• Модификаторы можно сочетать: <code>ссылка 0:15-0:45 mp3</code>\n\n"
    "<b>Качество и кнопки</b>\n"
    "• По умолчанию: <b>720p</b> (если ≤ 10 МБ), иначе <b>480p</b> (до 30 МБ). "
    "Лимит длины целого видео — 5 мин.\n"
    "• <b>1080p</b> доступно по кнопке или припиской <code>1080</code> "
    "(для коротких роликов до 30 сек и 25 МБ).\n"
    "• Над видео бот пишет качество и вес, а в подписи — только оригинальное описание.\n"
    "• Кнопки под видео (<code>⬆️</code> лучше, <code>⬇️</code> легче, "
    "<code>🎵 Только MP3</code>) позволяют перекачать ролик; "
    "при пересылке другу Telegram скрывает их сам.\n\n"
    "<b>Команды</b>\n"
    "• /help — эта памятка\n"
    "• /report — отправить жалобу представителю"
)


async def _safe_edit(message: Message, text: str, parse_mode: str | None = None) -> None:
    try:
        await message.edit_text(text, parse_mode=parse_mode)
    except TelegramBadRequest:
        pass
    except Exception as exc:
        logger.debug("Status edit failed: %s", exc)


async def _safe_delete(message: Message) -> None:
    try:
        await message.delete()
    except Exception:
        pass


def chunk_carousel_items(items: list[CarouselItem], max_size: int = 10) -> list[list[CarouselItem]]:
    """Split carousel items into Telegram-safe chunks of up to 10 items."""
    return [items[i : i + max_size] for i in range(0, len(items), max_size)]


def _build_video_keyboard(
    token: str,
    chosen_height: int,
    alternatives: list[QualityCandidate],
) -> InlineKeyboardMarkup:
    row: list[InlineKeyboardButton] = []
    for cand in alternatives:
        arrow = "⬆️" if cand.height > chosen_height else "⬇️"
        size_part = f" (~{cand.estimated_bytes / MIB:.0f} МБ)" if cand.estimated_bytes else ""
        row.append(
            InlineKeyboardButton(
                text=f"{arrow} {cand.height}p{size_part}",
                callback_data=f"dl:{token}:{cand.height}",
            )
        )
    row.append(InlineKeyboardButton(text="🎵 Только MP3", callback_data=f"dl:{token}:mp3"))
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

    @router.message(Command("report"))
    async def cmd_report(message: Message, bot: Bot) -> None:
        user_id = message.from_user.id if message.from_user else 0
        report_file = settings.data_dir / "report_video.mp4"

        if report_file.is_file() and report_file.stat().st_size > 0:
            st = report_file.stat()
            sig = f"{st.st_mtime_ns}:{st.st_size}"
            cached_sig = await db.get_setting("report_file_sig")
            cached_id = await db.get_setting("report_file_id")
            if cached_sig == sig and cached_id:
                try:
                    await bot.send_video(
                        chat_id=message.chat.id,
                        video=cached_id,
                        caption=REPORT_CAPTION,
                        reply_to_message_id=message.message_id,
                    )
                    return
                except Exception:
                    pass
            sent = await bot.send_video(
                chat_id=message.chat.id,
                video=FSInputFile(report_file),
                caption=REPORT_CAPTION,
                supports_streaming=True,
                reply_to_message_id=message.message_id,
            )
            if sent.video is not None:
                await db.set_setting("report_file_id", sent.video.file_id)
                await db.set_setting("report_file_sig", sig)
            return

        saved_id = await db.get_setting("report_file_id")
        if saved_id:
            await bot.send_video(
                chat_id=message.chat.id,
                video=saved_id,
                caption=REPORT_CAPTION,
                reply_to_message_id=message.message_id,
            )
            return

        if user_id == settings.owner_user_id:
            await message.reply(
                "Видео для /report ещё не задано.\n"
                "Отправь мне видео с подписью /setreport (или ответь /setreport на видео), "
                "либо положи файл data/report_video.mp4 на сервер."
            )
        else:
            await message.reply(
                "Спасибо, ваши слова важны для нас! Представитель временно отошёл."
            )

    async def _send_single_carousel_item(
        bot: Bot,
        chat_id: int,
        item: CarouselItem,
        caption: str | None,
    ) -> None:
        if item.kind == "photo":
            await bot.send_photo(
                chat_id=chat_id,
                photo=FSInputFile(item.path),
                caption=caption,
                parse_mode="HTML" if caption else None,
            )
        else:
            thumb = FSInputFile(item.thumb_path) if item.thumb_path else None
            await bot.send_video(
                chat_id=chat_id,
                video=FSInputFile(item.path),
                width=item.meta.width if item.meta else None,
                height=item.meta.height if item.meta else None,
                duration=int(round(item.meta.duration)) if item.meta else None,
                thumbnail=thumb,
                caption=caption,
                parse_mode="HTML" if caption else None,
                supports_streaming=True,
            )

    async def _send_result(
        bot: Bot,
        chat_id: int,
        user_id: int,
        request: ParsedRequest,
        result: VideoResult | AudioResult | CarouselResult,
        status_msg: Message,
    ) -> bool:
        await _safe_edit(status_msg, "⬆️ Отправляю...")
        t_up = time.perf_counter()

        if isinstance(result, VideoResult):
            token = await db.create_link_token(
                user_id=user_id,
                url=request.url,
                trim_start=request.trim.start if request.trim else None,
                trim_end=request.trim.end if request.trim else None,
            )
            kb = _build_video_keyboard(token, result.chosen_height, result.alternatives)
            thumb = FSInputFile(result.thumb_path) if result.thumb_path else None
            caption = build_video_caption(
                title=result.title,
                description=result.description,
                url=result.resolved_url or request.url,
            )
            await bot.send_video(
                chat_id=chat_id,
                video=FSInputFile(result.path),
                width=result.meta.width or None,
                height=result.meta.height or None,
                duration=int(round(result.meta.duration)) or None,
                thumbnail=thumb,
                caption=caption,
                parse_mode="HTML" if caption else None,
                supports_streaming=True,
                reply_markup=kb,
            )
            meta_line = format_video_meta_line(
                result.chosen_height,
                result.meta.size_bytes,
                request.trim,
            )
            await _safe_edit(status_msg, meta_line, parse_mode="HTML")
            logger.info(
                "telegram_upload_ms=%d kind=video", int((time.perf_counter() - t_up) * 1000)
            )
            return True

        if isinstance(result, AudioResult):
            await bot.send_audio(
                chat_id=chat_id,
                audio=FSInputFile(result.path),
                duration=result.duration or None,
                title=result.title,
                performer=result.performer,
            )
            logger.info(
                "telegram_upload_ms=%d kind=audio", int((time.perf_counter() - t_up) * 1000)
            )
            return False

        # CarouselResult: send in chunks of 10; any 1-item chunk uses send_photo/send_video
        caption = build_carousel_caption(
            title=result.title,
            description=result.description,
            url=result.resolved_url or request.url,
        )
        chunks = chunk_carousel_items(result.items, max_size=10)
        for chunk_idx, chunk in enumerate(chunks):
            chunk_caption = caption if chunk_idx == 0 else None
            if len(chunk) == 1:
                await _send_single_carousel_item(bot, chat_id, chunk[0], chunk_caption)
                continue

            media_group: list[InputMediaPhoto | InputMediaVideo] = []
            for item_idx, item in enumerate(chunk):
                item_caption = chunk_caption if item_idx == 0 else None
                item_pm = "HTML" if item_caption else None
                if item.kind == "photo":
                    media_group.append(
                        InputMediaPhoto(
                            media=FSInputFile(item.path),
                            caption=item_caption,
                            parse_mode=item_pm,
                        )
                    )
                else:
                    thumb = FSInputFile(item.thumb_path) if item.thumb_path else None
                    media_group.append(
                        InputMediaVideo(
                            media=FSInputFile(item.path),
                            width=item.meta.width if item.meta else None,
                            height=item.meta.height if item.meta else None,
                            duration=int(round(item.meta.duration)) if item.meta else None,
                            thumbnail=thumb,
                            caption=item_caption,
                            parse_mode=item_pm,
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
        logger.info("telegram_upload_ms=%d kind=carousel", int((time.perf_counter() - t_up) * 1000))
        return False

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
            keep_status = False
            async with queue.acquire(on_queued=on_queued):
                with queue.job_workdir() as workdir:
                    result = await downloader.download(request, workdir, on_status=on_status)
                    keep_status = await _send_result(
                        bot, chat_id, user_id, request, result, status_msg
                    )
            if not keep_status:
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
