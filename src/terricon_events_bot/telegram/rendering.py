from __future__ import annotations

import asyncio
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from weakref import WeakValueDictionary

from aiogram import Bot
from aiogram.enums import ChatAction, ParseMode
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.types import (
    FSInputFile,
    InlineKeyboardMarkup,
    InputMediaPhoto,
    LinkPreviewOptions,
)
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from terricon_events_bot.infrastructure.models import User

_TEXT_LIMIT = 4096
_CAPTION_LIMIT = 1024
_TYPING_TIMEOUT_SECONDS = 2


@dataclass(frozen=True, slots=True)
class Screen:
    text: str
    keyboard: InlineKeyboardMarkup
    image: str | Path | None = None

    def __post_init__(self) -> None:
        if not self.text or len(self.text) > _TEXT_LIMIT:
            raise ValueError("Screen text must fit a Telegram message")


class ScreenRenderer:
    def __init__(
        self,
        bot: Bot,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        self._bot = bot
        self._session_factory = session_factory
        self._user_locks: WeakValueDictionary[int, asyncio.Lock] = WeakValueDictionary()
        # Telegram file IDs of uploaded local assets, so each file is uploaded once per process.
        self._uploaded_file_ids: dict[Path, str] = {}

    async def show_typing(self, chat_id: int) -> None:
        """Tell the user the message has arrived; the answer never depends on it."""
        with suppress(TelegramAPIError):
            await self._bot.send_chat_action(
                chat_id=chat_id,
                action=ChatAction.TYPING,
                request_timeout=_TYPING_TIMEOUT_SECONDS,
            )

    async def render(
        self, user_id: int, chat_id: int, screen: Screen, *, fresh: bool = False
    ) -> int:
        """Show ``screen`` as the user's single bot screen.

        The current screen is edited in place unless ``fresh`` is set; then a new
        message is sent below the conversation and the old screen is deleted.
        """
        lock = self._user_locks.get(user_id)
        if lock is None:
            lock = asyncio.Lock()
            self._user_locks[user_id] = lock
        async with lock:
            return await self._render_serialized(user_id, chat_id, screen, fresh)

    async def _render_serialized(
        self, user_id: int, chat_id: int, screen: Screen, fresh: bool
    ) -> int:
        new_message_id: int | None = None
        old_message: tuple[int, int] | None = None
        async with self._session_factory() as session:
            user = await session.get(User, user_id)
            if user is None:
                raise LookupError("User does not exist")
            old_chat_id = user.current_menu_chat_id
            old_message_id = user.current_menu_message_id
            old_is_photo = user.current_menu_is_photo
        image = screen.image if len(screen.text) <= _CAPTION_LIMIT else None

        # Telegram cannot turn a photo message into a text one.
        editable = image is not None or not old_is_photo
        if not fresh and editable and old_chat_id == chat_id and old_message_id is not None:
            edited = await self._try_edit(chat_id, old_message_id, screen, image)
            if edited:
                if image is not None and not old_is_photo:
                    await self._remember_photo(user_id)
                return old_message_id

        try:
            new_message_id, is_photo = await self._send(chat_id, screen, image)
            async with self._session_factory() as session:
                async with session.begin():
                    user = await session.get(User, user_id, with_for_update=True)
                    if user is None:
                        raise LookupError("User does not exist")
                    user.current_menu_chat_id = chat_id
                    user.current_menu_message_id = new_message_id
                    user.current_menu_is_photo = is_photo
                    if old_chat_id is not None and old_message_id is not None:
                        old_message = (old_chat_id, old_message_id)
        except Exception:
            if new_message_id is not None:
                await self._try_delete(chat_id, new_message_id)
            raise

        if old_message is not None:
            await self._try_delete(*old_message)
        if new_message_id is None:  # pragma: no cover - _send either returns or raises
            raise RuntimeError("Telegram send returned no message ID")
        return new_message_id

    async def _try_edit(
        self,
        chat_id: int,
        message_id: int,
        screen: Screen,
        image: str | Path | None,
    ) -> bool:
        try:
            if image is None:
                await self._bot.edit_message_text(
                    chat_id=chat_id,
                    message_id=message_id,
                    text=screen.text,
                    parse_mode=ParseMode.HTML,
                    reply_markup=screen.keyboard,
                    link_preview_options=LinkPreviewOptions(is_disabled=True),
                )
            else:
                edited = await self._bot.edit_message_media(
                    chat_id=chat_id,
                    message_id=message_id,
                    media=InputMediaPhoto(
                        media=self._media_value(image),
                        caption=screen.text,
                        parse_mode=ParseMode.HTML,
                    ),
                    reply_markup=screen.keyboard,
                )
                self._remember_upload(image, edited)
        except TelegramBadRequest as error:
            if "message is not modified" in error.message.lower():
                return True
            return False
        return True

    async def _send(
        self,
        chat_id: int,
        screen: Screen,
        image: str | Path | None,
    ) -> tuple[int, bool]:
        """Send the screen; return the message ID and whether it became a photo."""
        if image is not None:
            try:
                message = await self._bot.send_photo(
                    chat_id=chat_id,
                    photo=self._media_value(image),
                    caption=screen.text,
                    parse_mode=ParseMode.HTML,
                    reply_markup=screen.keyboard,
                )
                self._remember_upload(image, message)
                return message.message_id, True
            except TelegramAPIError:
                self._forget_upload(image)
        message = await self._bot.send_message(
            chat_id=chat_id,
            text=screen.text,
            parse_mode=ParseMode.HTML,
            reply_markup=screen.keyboard,
            link_preview_options=LinkPreviewOptions(is_disabled=True),
        )
        return message.message_id, False

    async def _remember_photo(self, user_id: int) -> None:
        async with self._session_factory() as session:
            async with session.begin():
                await session.execute(
                    update(User).where(User.id == user_id).values(current_menu_is_photo=True)
                )

    async def _try_delete(self, chat_id: int, message_id: int) -> None:
        try:
            await self._bot.delete_message(chat_id=chat_id, message_id=message_id)
        except TelegramAPIError:
            return

    def _media_value(self, image: str | Path) -> str | FSInputFile:
        if isinstance(image, Path):
            return self._uploaded_file_ids.get(image.resolve()) or FSInputFile(image)
        return image

    def _remember_upload(self, image: str | Path | None, message: object) -> None:
        photo = getattr(message, "photo", None)
        if isinstance(image, Path) and isinstance(photo, list) and photo:
            file_id = getattr(photo[-1], "file_id", None)
            if isinstance(file_id, str):
                self._uploaded_file_ids[image.resolve()] = file_id

    def _forget_upload(self, image: str | Path | None) -> None:
        if isinstance(image, Path):
            self._uploaded_file_ids.pop(image.resolve(), None)
