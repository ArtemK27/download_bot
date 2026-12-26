"""Private-chat access control middleware, friend approval flow, and owner admin commands."""

from __future__ import annotations

import logging
import shutil
from collections.abc import Awaitable, Callable
from typing import Any

from aiogram import BaseMiddleware, Bot, F, Router
from aiogram.enums import ChatType
from aiogram.filters import Command
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    TelegramObject,
)

from bot.config import Settings
from bot.cookies import CookieStore
from bot.db import BotDatabase
from bot.media_tools import get_tool_versions
from bot.queue import JobQueue

logger = logging.getLogger(__name__)


def _format_user_label(user_id: int, username: str | None, full_name: str | None) -> str:
    parts: list[str] = []
    if full_name:
        parts.append(full_name)
    if username:
        parts.append(f"@{username}")
    parts.append(f"ID: {user_id}")
    return " · ".join(parts)


class PrivateAccessMiddleware(BaseMiddleware):
    """Restricts bot to private chats and allowed users; forwards access requests to owner."""

    def __init__(self, settings: Settings, db: BotDatabase) -> None:
        self._settings = settings
        self._db = db

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        if isinstance(event, Message):
            if event.chat.type != ChatType.PRIVATE:
                return None
            user = event.from_user
            if user is None:
                return None
            if user.id == self._settings.owner_user_id or await self._db.is_allowed(user.id):
                return await handler(event, data)
            await self._handle_unauthorized_message(event, data["bot"])
            return None

        if isinstance(event, CallbackQuery):
            if event.message is not None and event.message.chat.type != ChatType.PRIVATE:
                return None
            user = event.from_user
            if user is None:
                return None
            if user.id == self._settings.owner_user_id or await self._db.is_allowed(user.id):
                return await handler(event, data)
            await event.answer("Доступ закрыт.", show_alert=True)
            return None

        return await handler(event, data)

    async def _handle_unauthorized_message(self, message: Message, bot: Bot) -> None:
        user = message.from_user
        if user is None:
            return
        status, should_notify = await self._db.create_or_get_request(
            user_id=user.id,
            username=user.username,
            full_name=user.full_name,
        )
        if status == "rejected":
            await message.answer("Доступ закрыт.")
            return
        if not should_notify:
            await message.answer("Запрос уже отправлен владельцу, ожидай подтверждения.")
            return

        await message.answer(
            "Доступ к боту закрыт. Запрос отправлен владельцу — если он одобрит, я сразу напишу."
        )
        label = _format_user_label(user.id, user.username, user.full_name)
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text="✅ Одобрить", callback_data=f"auth:approve:{user.id}"
                    ),
                    InlineKeyboardButton(
                        text="❌ Отклонить", callback_data=f"auth:reject:{user.id}"
                    ),
                ]
            ]
        )
        try:
            await bot.send_message(
                chat_id=self._settings.owner_user_id,
                text=f"Новый запрос на доступ:\n{label}",
                reply_markup=kb,
            )
        except Exception as exc:
            logger.warning("Failed to notify owner about access request %s: %s", user.id, exc)


def build_admin_router(
    settings: Settings,
    db: BotDatabase,
    cookies: CookieStore,
    queue: JobQueue,
) -> Router:
    router = Router(name="admin")

    def _is_owner(user_id: int | None) -> bool:
        return user_id == settings.owner_user_id

    @router.callback_query(F.data.startswith("auth:"))
    async def handle_auth_decision(callback: CallbackQuery, bot: Bot) -> None:
        if not _is_owner(callback.from_user.id):
            await callback.answer("Только для владельца.", show_alert=True)
            return

        parts = (callback.data or "").split(":")
        if len(parts) != 3 or parts[1] not in ("approve", "reject"):
            await callback.answer("Некорректные данные.")
            return

        approve = parts[1] == "approve"
        try:
            target_uid = int(parts[2])
        except ValueError:
            await callback.answer("Некорректный ID.")
            return

        applied, username, full_name = await db.decide_request(
            user_id=target_uid,
            approve=approve,
            added_by=settings.owner_user_id,
        )
        if not applied:
            await callback.answer("Заявка уже обработана.")
            return

        label = _format_user_label(target_uid, username, full_name)
        if approve:
            if callback.message is not None:
                await callback.message.edit_text(f"✅ Одобрено: {label}")
            await callback.answer("Доступ открыт.")
            try:
                await bot.send_message(
                    chat_id=target_uid,
                    text=(
                        "✅ Доступ открыт! Просто скинь ссылку на видео, Shorts, Reels, TikTok "
                        "или фотокарусель."
                    ),
                )
            except Exception as exc:
                logger.warning("Could not notify approved user %s: %s", target_uid, exc)
        else:
            if callback.message is not None:
                await callback.message.edit_text(f"❌ Отклонено: {label}")
            await callback.answer("Отклонено.")

    @router.message(F.video & F.caption.startswith("/setreport"))
    async def cmd_setreport_with_video(message: Message) -> None:
        if not _is_owner(message.from_user.id if message.from_user else None):
            return
        if message.video is None:
            return
        await db.set_setting("report_file_id", message.video.file_id)
        await db.delete_setting("report_file_sig")
        await message.answer("✅ Видео для /report сохранено. Проверь командой /report")

    @router.message(Command("setreport"))
    async def cmd_setreport_reply(message: Message) -> None:
        if not _is_owner(message.from_user.id if message.from_user else None):
            return
        reply_video = message.reply_to_message.video if message.reply_to_message else None
        if reply_video is None:
            await message.answer(
                "Отправь видео с подписью /setreport или ответь /setreport на нужное видео."
            )
            return
        await db.set_setting("report_file_id", reply_video.file_id)
        await db.delete_setting("report_file_sig")
        await message.answer("✅ Видео для /report сохранено. Проверь командой /report")

    @router.message(Command("users"))
    async def cmd_users(message: Message) -> None:
        if not _is_owner(message.from_user.id if message.from_user else None):
            return
        users = await db.list_allowed_users()
        if not users:
            await message.answer("Список пуст.")
            return
        lines = ["Пользователи с доступом:"]
        for u in users:
            role = " (владелец)" if u.user_id == settings.owner_user_id else ""
            lines.append(f"• {_format_user_label(u.user_id, u.username, u.full_name)}{role}")
        await message.answer("\n".join(lines))

    @router.message(Command("allow"))
    async def cmd_allow(message: Message) -> None:
        if not _is_owner(message.from_user.id if message.from_user else None):
            return
        args = (message.text or "").split()
        if len(args) != 2 or not args[1].isdigit():
            await message.answer("Использование: /allow <user_id>")
            return
        target_uid = int(args[1])
        await db.allow_user(user_id=target_uid, added_by=settings.owner_user_id)
        await message.answer(f"✅ Пользователь {target_uid} добавлен.")

    @router.message(Command("revoke"))
    async def cmd_revoke(message: Message) -> None:
        if not _is_owner(message.from_user.id if message.from_user else None):
            return
        args = (message.text or "").split()
        if len(args) != 2 or not args[1].isdigit():
            await message.answer("Использование: /revoke <user_id>")
            return
        target_uid = int(args[1])
        if target_uid == settings.owner_user_id:
            await message.answer("Нельзя удалить владельца.")
            return
        removed = await db.revoke_user(target_uid)
        reply = (
            f"✅ Доступ для {target_uid} закрыт."
            if removed
            else f"Пользователь {target_uid} не найден."
        )
        await message.answer(reply)

    @router.message(Command("status"))
    async def cmd_status(message: Message) -> None:
        if not _is_owner(message.from_user.id if message.from_user else None):
            return
        versions = await get_tool_versions()
        cookie_files = cookies.list_available()
        disk = shutil.disk_usage(settings.data_dir if settings.data_dir.exists() else "/")
        free_gb = disk.free / (1024**3)
        total_gb = disk.total / (1024**3)
        report_ready = bool(await db.get_setting("report_file_id")) or (
            settings.data_dir / "report_video.mp4"
        ).is_file()
        lines = [
            "Статус бота:",
            f"• Очередь: активных {queue.active_count}, ждут {queue.waiting_count}",
            f"• Диск: свободно {free_gb:.2f} / {total_gb:.2f} ГБ",
            f"• Cookies: {', '.join(cookie_files) if cookie_files else 'нет'}",
            f"• /report видео: {'задано' if report_ready else 'не задано'}",
            f"• yt-dlp: {versions.get('yt-dlp', '?')}",
            f"• gallery-dl: {versions.get('gallery-dl', '?')}",
            f"• deno: {versions.get('deno', '?')}",
            f"• ffmpeg: {versions.get('ffmpeg', '?')[:45]}",
        ]
        await message.answer("\n".join(lines))

    return router
