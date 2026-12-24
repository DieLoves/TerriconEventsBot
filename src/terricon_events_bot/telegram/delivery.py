from __future__ import annotations

from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from datetime import timedelta

from aiogram import Bot
from aiogram.exceptions import (
    ClientDecodeError,
    TelegramAPIError,
    TelegramForbiddenError,
    TelegramNetworkError,
    TelegramRetryAfter,
    TelegramServerError,
)
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, LinkPreviewOptions

from terricon_events_bot.application.notifications import EventButton, TelegramSendError
from terricon_events_bot.telegram.callbacks import NotificationEventCallback

_MAX_RETRY_AFTER_SECONDS = 24 * 60 * 60


class AiogramTelegramGateway:
    def __init__(self, bot: Bot) -> None:
        self._bot = bot

    async def send_message(
        self, telegram_id: int, text: str, buttons: Sequence[EventButton] = ()
    ) -> int:
        keyboard = (
            InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        InlineKeyboardButton(
                            text=button.label,
                            callback_data=NotificationEventCallback(
                                event_id=button.event_id
                            ).pack(),
                        )
                    ]
                    for button in buttons
                ]
            )
            if buttons
            else None
        )
        with telegram_send_errors():
            message = await self._bot.send_message(
                chat_id=telegram_id,
                text=text,
                reply_markup=keyboard,
                link_preview_options=LinkPreviewOptions(is_disabled=True),
            )
        return message.message_id


@contextmanager
def telegram_send_errors() -> Iterator[None]:
    try:
        yield
    except TelegramAPIError as error:
        raise normalize_telegram_error(error) from error
    except ClientDecodeError as error:
        # A body that is not JSON is an error page of a proxy in front of Telegram. Valid
        # JSON of an unknown shape may follow an accepted message, so it stays unexpected.
        if isinstance(error.data, str):
            raise TelegramSendError("telegram_transient", transient=True) from error
        raise


def normalize_telegram_error(error: TelegramAPIError) -> TelegramSendError:
    if isinstance(error, TelegramForbiddenError):
        return TelegramSendError("telegram_forbidden", blocked=True)
    if isinstance(error, TelegramRetryAfter):
        return TelegramSendError(
            "telegram_retry_after",
            transient=True,
            retry_after=timedelta(seconds=min(max(error.retry_after, 0), _MAX_RETRY_AFTER_SECONDS)),
        )
    if isinstance(error, (TelegramNetworkError, TelegramServerError)):
        return TelegramSendError("telegram_transient", transient=True)
    return TelegramSendError("telegram_permanent")
