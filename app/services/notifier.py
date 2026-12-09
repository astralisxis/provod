from __future__ import annotations

import asyncio
import logging

from ..config import settings

log = logging.getLogger("provod.notifier")


class Notifier:
    def __init__(self) -> None:
        self.bot = None
        self.admins: list[int] = []
        self.loop: asyncio.AbstractEventLoop | None = None

    def configure(self, bot, admins: list[int]) -> None:
        self.bot = bot
        self.admins = admins
        try:
            self.loop = asyncio.get_running_loop()
        except RuntimeError:
            self.loop = None

    @property
    def enabled(self) -> bool:
        return self.bot is not None and bool(self.admins)

    async def send(self, text: str, reply_markup=None) -> None:
        if not self.enabled:
            return
        for admin_id in self.admins:
            try:
                await self.bot.send_message(
                    admin_id,
                    text,
                    disable_web_page_preview=True,
                    reply_markup=reply_markup,
                )
            except Exception:  # noqa: BLE001
                log.exception("Не удалось отправить уведомление в Telegram (%s)", admin_id)

    async def send_to(self, chat_id: int, text: str, reply_markup=None) -> None:
        """Личное сообщение конкретному чату — например, оператору диалога."""
        if not self.enabled:
            return
        try:
            await self.bot.send_message(
                chat_id,
                text,
                disable_web_page_preview=True,
                reply_markup=reply_markup,
            )
        except Exception:  # noqa: BLE001
            log.exception("Не удалось отправить сообщение в чат %s", chat_id)

    async def send_photo(self, png: bytes, caption: str = "") -> None:
        if not self.enabled:
            return
        from aiogram.types import BufferedInputFile

        for admin_id in self.admins:
            try:
                await self.bot.send_photo(
                    admin_id,
                    BufferedInputFile(png, filename="qr.png"),
                    caption=caption[:1024],
                )
            except Exception:  # noqa: BLE001
                log.exception("Не удалось отправить QR в Telegram (%s)", admin_id)

    def send_bg(self, text: str, reply_markup=None) -> None:
        if not self.enabled or self.loop is None:
            return
        try:
            asyncio.run_coroutine_threadsafe(
                self.send(text, reply_markup=reply_markup), self.loop
            )
        except RuntimeError:
            log.debug("Не удалось запланировать уведомление", exc_info=True)

    def send_to_bg(self, chat_id: int, text: str, reply_markup=None) -> None:
        if not self.enabled or self.loop is None:
            return
        try:
            asyncio.run_coroutine_threadsafe(
                self.send_to(chat_id, text, reply_markup=reply_markup), self.loop
            )
        except RuntimeError:
            log.debug("Не удалось запланировать личное сообщение", exc_info=True)

    def send_photo_bg(self, png: bytes, caption: str = "") -> None:
        if not self.enabled or self.loop is None:
            return
        try:
            asyncio.run_coroutine_threadsafe(self.send_photo(png, caption), self.loop)
        except RuntimeError:
            log.debug("Не удалось запланировать отправку QR", exc_info=True)


notifier = Notifier()
# Отдельный бот для компактных логов по лидам (товар, сумма, язык, кошелёк).
log_notifier = Notifier()
