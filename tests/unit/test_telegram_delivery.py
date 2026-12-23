from collections.abc import Awaitable, Callable
from datetime import timedelta
from typing import Any, cast
from unittest.mock import AsyncMock, Mock

import pytest
from aiogram import Bot
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.exceptions import (
    ClientDecodeError,
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramNetworkError,
    TelegramRetryAfter,
)
from aiogram.methods import SendMessage

from terricon_events_bot.application.delivery import EventButton, TelegramSendError
from terricon_events_bot.telegram.broadcasts import AiogramBroadcastGateway
from terricon_events_bot.telegram.delivery import AiogramTelegramGateway


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("telegram_error", "code", "transient", "blocked", "retry_after"),
    (
        (
            TelegramForbiddenError(SendMessage(chat_id=1, text="x"), "forbidden"),
            "telegram_forbidden",
            False,
            True,
            None,
        ),
        (
            TelegramRetryAfter(SendMessage(chat_id=1, text="x"), "later", 12),
            "telegram_retry_after",
            True,
            False,
            timedelta(seconds=12),
        ),
        (
            TelegramNetworkError(SendMessage(chat_id=1, text="x"), "network"),
            "telegram_transient",
            True,
            False,
            None,
        ),
        (
            TelegramBadRequest(SendMessage(chat_id=1, text="x"), "bad"),
            "telegram_permanent",
            False,
            False,
            None,
        ),
    ),
)
async def test_aiogram_gateway_classifies_delivery_errors(
    telegram_error: Exception,
    code: str,
    transient: bool,
    blocked: bool,
    retry_after: timedelta | None,
) -> None:
    bot = Mock(spec=Bot)
    bot.send_message = AsyncMock(side_effect=telegram_error)
    gateway = AiogramTelegramGateway(cast(Any, bot))

    with pytest.raises(TelegramSendError) as captured:
        await gateway.send_message(100, "message")

    assert captured.value.code == code
    assert captured.value.transient is transient
    assert captured.value.blocked is blocked
    assert captured.value.retry_after == retry_after


@pytest.mark.asyncio
async def test_retry_after_is_bounded_before_timedelta_conversion() -> None:
    bot = Mock(spec=Bot)
    bot.send_message = AsyncMock(
        side_effect=TelegramRetryAfter(
            SendMessage(chat_id=1, text="x"),
            "later",
            10**100,
        )
    )
    gateway = AiogramTelegramGateway(cast(Any, bot))

    with pytest.raises(TelegramSendError) as captured:
        await gateway.send_message(100, "message")

    assert captured.value.retry_after == timedelta(days=1)


@pytest.mark.asyncio
async def test_gateway_attaches_event_buttons_only_when_present() -> None:
    bot = Mock(spec=Bot)
    bot.send_message = AsyncMock(return_value=Mock(message_id=7))
    gateway = AiogramTelegramGateway(cast(Any, bot))

    await gateway.send_message(100, "digest", (EventButton(42, "📋 Открыть в боте"),))
    await gateway.send_message(100, "plain")

    keyboard = bot.send_message.await_args_list[0].kwargs["reply_markup"]
    assert [
        [(item.text, item.callback_data) for item in row] for row in keyboard.inline_keyboard
    ] == [[("📋 Открыть в боте", "ne:42")]]
    assert bot.send_message.await_args_list[1].kwargs["reply_markup"] is None


SENDS: tuple[Callable[[Bot], Awaitable[int]], ...] = (
    lambda bot: AiogramTelegramGateway(bot).send_message(1, "text"),
    lambda bot: AiogramBroadcastGateway(bot).send_message(1, "text"),
    lambda bot: AiogramBroadcastGateway(bot).send_photo(1, "file-id"),
)


def bot_answering(status_code: int, content: str) -> Bot:
    """A bot whose session feeds ``content`` through aiogram's real response parsing."""
    session = AiohttpSession()

    async def make_request(bot: Bot, method: Any, timeout: int | None = None) -> Any:
        return session.check_response(bot, method, status_code, content).result

    session.make_request = make_request  # type: ignore[method-assign]
    return Bot("123456:abcdefghijklmnopqrstuvwxyzABCDE12345678", session=session)


@pytest.mark.asyncio
@pytest.mark.parametrize("send", SENDS, ids=("digest", "broadcast-text", "broadcast-photo"))
async def test_html_error_page_is_a_transient_failure(
    send: Callable[[Bot], Awaitable[int]],
) -> None:
    with pytest.raises(TelegramSendError) as caught:
        await send(bot_answering(502, "<html><h1>502 Bad Gateway</h1></html>"))

    assert caught.value.code == "telegram_transient"
    assert caught.value.transient


@pytest.mark.asyncio
@pytest.mark.parametrize("send", SENDS, ids=("digest", "broadcast-text", "broadcast-photo"))
async def test_json_of_an_unknown_shape_stays_an_unexpected_failure(
    send: Callable[[Bot], Awaitable[int]],
) -> None:
    # Telegram may have accepted the message, so repeating it must stay limited.
    with pytest.raises(ClientDecodeError):
        await send(bot_answering(200, '{"ok": true, "result": {"unexpected": 1}}'))
