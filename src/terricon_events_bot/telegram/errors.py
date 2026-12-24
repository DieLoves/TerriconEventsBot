"""Telegram failures that must not leave the user without an answer."""

from __future__ import annotations

import logging
import traceback
from collections.abc import Awaitable, Callable
from contextlib import suppress
from typing import Any

from aiogram import Bot, Dispatcher
from aiogram.client.session.middlewares.base import (
    BaseRequestMiddleware,
    NextRequestMiddlewareType,
)
from aiogram.dispatcher.event.bases import CancelHandler
from aiogram.enums import ChatType
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramForbiddenError
from aiogram.methods import AnswerCallbackQuery, TelegramMethod
from aiogram.methods.base import Response, TelegramType
from aiogram.types import ErrorEvent, Message, TelegramObject, Update

from terricon_events_bot.domain.enums import Locale
from terricon_events_bot.localization import LocalizationCatalog

_LOGGER = logging.getLogger(__name__)
_EXPIRED_QUERY_REFUSALS = ("query is too old", "query id is invalid")
# UserContextMiddleware leaves the locale on the exception: the error handler
# cannot see router data and must not query the database again.
USER_LOCALE_ATTRIBUTE = "user_locale"


class ExpiredCallbackMiddleware(BaseRequestMiddleware):
    """A late answer to a button only loses its toast; the action must go on."""

    async def __call__(
        self,
        make_request: NextRequestMiddlewareType[TelegramType],
        bot: Bot,
        method: TelegramMethod[TelegramType],
    ) -> Response[TelegramType]:
        try:
            return await make_request(bot, method)
        except TelegramBadRequest as error:
            description = error.message.lower()
            if isinstance(method, AnswerCallbackQuery) and any(
                refusal in description for refusal in _EXPIRED_QUERY_REFUSALS
            ):
                _LOGGER.debug("Expired button query answer dropped")
                return True  # type: ignore[return-value]  # the method's own result type
            raise


def is_addressed_to_bot(message: Message) -> bool:
    """Whether a message expects an answer: group chatter and service messages do not."""
    if message.chat.type == ChatType.PRIVATE:
        return True
    return (message.text or message.caption or "").startswith("/")


async def _ignore_cancelled(
    handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
    event: TelegramObject,
    data: dict[str, Any],
) -> Any:
    try:
        return await handler(event, data)
    except CancelHandler:
        return None


def register_error_handling(dispatcher: Dispatcher, localizations: LocalizationCatalog) -> None:
    async def handle_error(event: ErrorEvent) -> None:
        error = event.exception
        if isinstance(error, TelegramBadRequest) and (
            "message is not modified" in error.message.lower()
        ):
            return
        _LOGGER.error(
            "Update handling failed",
            extra={
                "error_type": type(error).__name__,
                "update_kind": _update_kind(event.update),
                **failure_details(error),
            },
        )
        if isinstance(error, TelegramForbiddenError):
            return
        # Without the locale attribute no handler had accepted the message yet.
        message = event.update.message
        accepted = hasattr(error, USER_LOCALE_ATTRIBUTE)
        if message is not None and not accepted and not is_addressed_to_bot(message):
            return
        locale = getattr(error, USER_LOCALE_ATTRIBUTE, Locale.RU)
        try:
            await _reply(event.update, localizations.get(locale, "errors.generic"))
        except Exception as reply_error:
            _LOGGER.warning(
                "Error reply failed",
                extra={"reply_error_type": type(reply_error).__name__},
            )

    # Registered after aiogram's own errors middleware, so it stops the signal first.
    dispatcher.update.outer_middleware(_ignore_cancelled)
    dispatcher.errors.register(handle_error)


async def _reply(update: Update, text: str) -> None:
    if update.message is not None:
        await update.message.answer(text)
    elif (callback := update.callback_query) is not None:
        if callback.message is None:
            await callback.answer(text, show_alert=True)
            return
        # The button is often answered before the failure, and a second answer shows
        # nothing: stop the spinner and say it in the chat.
        # A refusal here must not cost the user the message.
        with suppress(TelegramAPIError):
            await callback.answer()
        await callback.message.answer(text)


def failure_details(error: BaseException) -> dict[str, object]:
    """Describe an exception for the log without its text.

    No ``exc_info`` either: Telegram and SQLAlchemy errors quote message texts and
    parameters. Frames hold only file names and source lines.
    """
    return {
        "traceback": "".join(traceback.format_tb(error.__traceback__)),
        "cause_types": [type(cause).__name__ for cause in _causes(error)],
        "sqlstate": _sqlstate(error),
    }


def _causes(error: BaseException) -> list[BaseException]:
    causes: list[BaseException] = []
    seen = {id(error)}
    current = error.__cause__ or error.__context__
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        causes.append(current)
        current = current.__cause__ or current.__context__
    return causes


def _sqlstate(error: BaseException) -> str | None:
    for item in (error, *_causes(error)):
        if isinstance(state := getattr(item, "sqlstate", None), str):
            return state
    return None


def _update_kind(update: Update) -> str:
    try:
        return update.event_type
    except LookupError:
        return "unknown"
