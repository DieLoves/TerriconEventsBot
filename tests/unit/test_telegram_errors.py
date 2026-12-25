from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncGenerator, Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TypeVar, cast
from unittest.mock import AsyncMock, Mock

import pytest
from aiogram import Bot, Router
from aiogram.client.session.base import BaseSession
from aiogram.dispatcher.event.bases import CancelHandler, SkipHandler
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.methods import AnswerCallbackQuery, SendMessage, TelegramMethod
from aiogram.types import CallbackQuery, Message, Update
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from terricon_events_bot.application.users import UserContext, UserService
from terricon_events_bot.composition import Foundation, build_foundation
from terricon_events_bot.config import Settings
from terricon_events_bot.domain.enums import Locale
from terricon_events_bot.infrastructure.logging import JsonFormatter
from terricon_events_bot.infrastructure.models import User
from terricon_events_bot.localization import LocalizationCatalog
from terricon_events_bot.runtime import build_dispatcher
from terricon_events_bot.telegram.callbacks import NavigationCallback, NavigationView
from terricon_events_bot.telegram.errors import ExpiredCallbackMiddleware
from terricon_events_bot.telegram.middleware import UserContextMiddleware
from terricon_events_bot.telegram.router import build_user_router

PROJECT_ROOT = Path(__file__).resolve().parents[2]
LOCALIZATIONS = LocalizationCatalog.load(PROJECT_ROOT / "locales")
GENERIC_RU = LOCALIZATIONS.get(Locale.RU, "errors.generic")
GENERIC_KZ = LOCALIZATIONS.get(Locale.KZ, "errors.generic")
EXPIRED = "Bad Request: query is too old and response timeout expired or query ID is invalid"
SECRET = "private message text"
# Kept in a name: the logged traceback quotes source lines, which must not hold the values.
QUOTED = f"{SECRET} 100200300"
Result = TypeVar("Result")
Handler = Callable[..., Awaitable[None]]


class RefusingSession(BaseSession):
    """Records every request and refuses the method types listed in ``refusals``."""

    def __init__(self) -> None:
        super().__init__()
        self.methods: list[TelegramMethod[Any]] = []
        self.refusals: dict[type, Exception] = {}

    async def make_request(
        self,
        bot: Bot,
        method: TelegramMethod[Result],
        timeout: int | None = None,  # noqa: ASYNC109 - framework override
    ) -> Result:
        self.methods.append(method)
        if (error := self.refusals.get(type(method))) is not None:
            raise error
        return cast(Result, True)

    async def close(self) -> None:
        return None

    async def stream_content(
        self,
        url: str,
        headers: dict[str, Any] | None = None,
        timeout: int = 30,  # noqa: ASYNC109 - framework override
        chunk_size: int = 65536,
        raise_for_status: bool = True,
    ) -> AsyncGenerator[bytes]:
        if False:  # pragma: no cover - satisfies the async-generator protocol
            yield b""


@dataclass
class Harness:
    session: RefusingSession
    bot: Bot
    users: Mock
    handled: list[str]

    def alerts(self) -> list[AnswerCallbackQuery]:
        return [item for item in self.session.methods if isinstance(item, AnswerCallbackQuery)]

    def texts(self) -> list[str]:
        return [item.text for item in self.session.methods if isinstance(item, SendMessage)]


def bad_request(message: str) -> TelegramBadRequest:
    return TelegramBadRequest(method=AnswerCallbackQuery(callback_query_id="1"), message=message)


def build_harness(locale: Locale = Locale.KZ) -> Harness:
    session = RefusingSession()
    session.middleware(ExpiredCallbackMiddleware())
    bot = Bot("123456:abcdefghijklmnopqrstuvwxyzABCDE12345678", session=session)
    users = Mock(spec=UserService)
    user = User(id=1, telegram_id=100200300, locale=locale, onboarding_completed=True)
    users.resolve = AsyncMock(return_value=UserContext(user, is_admin=False))
    return Harness(session, bot, users, [])


async def feed(
    harness: Harness,
    update: dict[str, Any],
    handler: Handler,
) -> None:
    router = Router()
    middleware = UserContextMiddleware(cast(UserService, harness.users), LOCALIZATIONS)
    router.message.outer_middleware(middleware)
    router.callback_query.outer_middleware(middleware)
    child = Router()
    child.message.register(handler)
    child.callback_query.register(handler)
    router.include_router(child)
    await dispatch(harness, update, router)


async def dispatch(harness: Harness, update: dict[str, Any], router: Router) -> None:
    foundation = Mock(telegram_router=router, localizations=LOCALIZATIONS)
    dispatcher = build_dispatcher(cast(Foundation, foundation))
    try:
        await dispatcher.feed_update(
            harness.bot, Update.model_validate(update, context={"bot": harness.bot})
        )
    finally:
        await dispatcher.storage.close()


def sender() -> dict[str, Any]:
    return {"id": 100200300, "is_bot": False, "first_name": "Name"}


def message(chat_type: str = "private") -> dict[str, Any]:
    return {
        "message_id": 10,
        "date": 1_700_000_000,
        "chat": {"id": 100200300, "type": chat_type},
        "from": sender(),
        "text": SECRET,
    }


def message_update(chat_type: str = "private") -> dict[str, Any]:
    return {"update_id": 1, "message": message(chat_type)}


def callback_update(data: str = "x", *, inline: bool = False) -> dict[str, Any]:
    query: dict[str, Any] = {
        "id": "callback-1",
        "from": sender(),
        "chat_instance": "instance",
        "data": data,
    }
    if inline:
        query["inline_message_id"] = "inline-1"
    else:
        query["message"] = message()
    return {"update_id": 1, "callback_query": query}


async def broken(event: Message | CallbackQuery) -> None:
    raise RuntimeError(QUOTED)


@pytest.mark.asyncio
@pytest.mark.parametrize(("locale", "expected"), [(Locale.RU, GENERIC_RU), (Locale.KZ, GENERIC_KZ)])
async def test_failed_message_is_answered_in_the_user_language(
    locale: Locale, expected: str
) -> None:
    harness = build_harness(locale)

    await feed(harness, message_update(), broken)

    assert harness.texts() == [expected]


@pytest.mark.asyncio
async def test_failed_callback_stops_the_spinner_and_sends_a_message() -> None:
    harness = build_harness()

    await feed(harness, callback_update(), broken)

    assert len(harness.alerts()) == 1
    assert harness.texts() == [GENERIC_KZ]


@pytest.mark.asyncio
async def test_failed_inline_callback_without_message_shows_an_alert() -> None:
    harness = build_harness()

    await feed(harness, callback_update(inline=True), broken)

    assert [(item.text, item.show_alert) for item in harness.alerts()] == [(GENERIC_KZ, True)]
    assert harness.texts() == []


@pytest.mark.asyncio
async def test_failure_before_the_user_is_loaded_is_answered_in_russian() -> None:
    harness = build_harness()
    harness.users.resolve = AsyncMock(side_effect=SQLAlchemyError("database is down"))

    await feed(harness, message_update(), broken)

    assert harness.texts() == [GENERIC_RU]
    harness.users.resolve.assert_awaited_once()


@pytest.mark.asyncio
async def test_error_reply_in_a_group_carries_no_details() -> None:
    harness = build_harness(Locale.RU)

    await feed(harness, message_update("supergroup"), broken)

    assert harness.texts() == [GENERIC_RU]


@pytest.mark.asyncio
async def test_error_log_has_type_kind_and_frames_but_no_data(
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def chained(event: Message) -> None:
        try:
            raise ValueError(QUOTED)
        except ValueError as error:
            raise RuntimeError(QUOTED) from error

    harness = build_harness()

    await feed(harness, message_update(), chained)

    (record,) = [item for item in caplog.records if item.levelno >= logging.ERROR]
    assert record.__dict__["error_type"] == "RuntimeError"
    assert record.__dict__["update_kind"] == "message"
    assert "in chained" in record.__dict__["traceback"]
    assert record.exc_info is None
    logged = f"{record.getMessage()} {record.__dict__}"
    assert SECRET not in logged
    assert "100200300" not in logged


@pytest.mark.asyncio
async def test_blocked_user_gets_no_reply() -> None:
    async def blocked(event: Message) -> None:
        raise TelegramForbiddenError(
            method=SendMessage(chat_id=1, text="x"),
            message="Forbidden: bot was blocked by the user",
        )

    harness = build_harness()

    await feed(harness, message_update(), blocked)

    assert harness.session.methods == []


@pytest.mark.asyncio
async def test_unchanged_message_is_not_an_error(caplog: pytest.LogCaptureFixture) -> None:
    async def unchanged(event: Message) -> None:
        raise bad_request("Bad Request: message is not modified")

    harness = build_harness()

    await feed(harness, message_update(), unchanged)

    assert harness.session.methods == []
    assert not [item for item in caplog.records if item.levelno >= logging.WARNING]


@pytest.mark.asyncio
@pytest.mark.parametrize("signal", [SkipHandler, CancelHandler])
async def test_flow_control_signals_are_not_errors(
    signal: type[Exception], caplog: pytest.LogCaptureFixture
) -> None:
    async def control(event: Message) -> None:
        raise signal

    harness = build_harness()

    await feed(harness, message_update(), control)

    assert harness.session.methods == []
    assert not [item for item in caplog.records if item.levelno >= logging.WARNING]


@pytest.mark.asyncio
async def test_failure_to_reply_does_not_escape_the_error_handler(
    caplog: pytest.LogCaptureFixture,
) -> None:
    harness = build_harness()
    harness.session.refusals[SendMessage] = bad_request(f"Bad Request: {SECRET}")

    await feed(harness, message_update(), broken)

    assert harness.texts() == [GENERIC_KZ]
    assert SECRET not in caplog.text
    assert any(
        item.__dict__.get("reply_error_type") == "TelegramBadRequest" for item in caplog.records
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "refusal",
    [EXPIRED, "Bad Request: query is too old", "Bad Request: QUERY_ID_INVALID query ID is invalid"],
)
async def test_expired_button_query_does_not_interrupt_the_screen_update(refusal: str) -> None:
    harness = build_harness(Locale.RU)
    harness.session.refusals[AnswerCallbackQuery] = bad_request(refusal)
    renderer = Mock()
    renderer.render = AsyncMock(return_value=10)
    views = Mock()
    router = build_user_router(
        cast(UserService, harness.users),
        Mock(),
        Mock(),
        Mock(),
        renderer,
        views,
        Mock(),
        UserContextMiddleware(cast(UserService, harness.users), LOCALIZATIONS),
    )

    await dispatch(
        harness, callback_update(NavigationCallback(view=NavigationView.MENU).pack()), router
    )

    renderer.render.assert_awaited_once()
    assert harness.texts() == []


@pytest.mark.asyncio
async def test_other_callback_answer_refusals_still_surface() -> None:
    async def answer(callback: CallbackQuery) -> None:
        await callback.answer()

    harness = build_harness()
    harness.session.refusals[AnswerCallbackQuery] = bad_request("Bad Request: MESSAGE_TOO_LONG")

    await feed(harness, callback_update(), answer)

    assert harness.texts() == [GENERIC_KZ]


@pytest.mark.asyncio
async def test_same_refusal_of_another_method_still_surfaces() -> None:
    async def send(event: Message) -> None:
        await event.answer("hello")

    harness = build_harness()
    harness.session.refusals[SendMessage] = bad_request(EXPIRED)

    await feed(harness, message_update(), send)

    assert harness.texts() == ["hello", GENERIC_KZ]


@pytest.mark.asyncio
async def test_production_bot_tolerates_expired_button_queries() -> None:
    settings = Settings(
        _env_file=None,
        BASE_URL="https://api.example.test/events",
        TELEGRAM_BOT_TOKEN="123456:abcdefghijklmnopqrstuvwxyzABCDE12345678",
        GROQ_API_KEY="groq-secret",
        DATABASE_URL="postgresql+asyncpg://user:pass@db/events",
        ADMIN_TELEGRAM_IDS="100001",
        ACCESS_MODE="allowlist",
        ALLOWED_TELEGRAM_IDS="100001",
    )
    foundation = build_foundation(settings, PROJECT_ROOT)
    try:
        assert any(
            isinstance(item, ExpiredCallbackMiddleware)
            for item in foundation.bot.session.middleware
        )
    finally:
        await foundation.close()


def group_update(**content: Any) -> dict[str, Any]:
    payload = message("supergroup")
    del payload["text"]
    return {"update_id": 1, "message": {**payload, **content}}


ORDINARY_GROUP_CONTENT: list[dict[str, Any]] = [
    {"text": "see you tomorrow"},
    {"new_chat_members": [{"id": 100200300, "is_bot": False, "first_name": "Name"}]},
    {"left_chat_member": {"id": 100200300, "is_bot": False, "first_name": "Name"}},
]


@pytest.mark.asyncio
@pytest.mark.parametrize("content", ORDINARY_GROUP_CONTENT, ids=["text", "join", "leave"])
async def test_ordinary_group_message_gets_no_error_reply_before_the_user_is_loaded(
    content: dict[str, Any], caplog: pytest.LogCaptureFixture
) -> None:
    harness = build_harness()
    harness.users.resolve = AsyncMock(side_effect=SQLAlchemyError("database is down"))

    await feed(harness, group_update(**content), broken)

    assert harness.session.methods == []
    assert [item for item in caplog.records if item.levelno >= logging.ERROR]


@pytest.mark.asyncio
async def test_group_command_is_answered_when_the_user_cannot_be_loaded() -> None:
    harness = build_harness()
    harness.users.resolve = AsyncMock(side_effect=SQLAlchemyError("database is down"))

    await feed(harness, group_update(text="/status"), broken)

    assert harness.texts() == [GENERIC_RU]


FORBIDDEN_RU = LOCALIZATIONS.get(Locale.RU, "errors.forbidden")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("update", "replies"),
    [
        *((group_update(**content), []) for content in ORDINARY_GROUP_CONTENT),
        (group_update(text="/status"), [FORBIDDEN_RU]),
        (message_update(), [FORBIDDEN_RU]),
    ],
    ids=["group-text", "group-join", "group-leave", "group-command", "private-text"],
)
async def test_access_denial_stays_silent_for_ordinary_group_messages(
    update: dict[str, Any], replies: list[str]
) -> None:
    harness = build_harness()
    harness.users.resolve = AsyncMock(return_value=None)
    handled: list[object] = []

    async def handler(event: Message) -> None:
        handled.append(event)

    await feed(harness, update, handler)

    assert harness.texts() == replies
    assert handled == []


@pytest.mark.asyncio
async def test_access_denial_still_answers_a_group_button() -> None:
    harness = build_harness()
    harness.users.resolve = AsyncMock(return_value=None)
    update = callback_update()
    update["callback_query"]["message"] = message("supergroup")

    await feed(harness, update, broken)

    assert [(item.text, item.show_alert) for item in harness.alerts()] == [(FORBIDDEN_RU, True)]


class DriverError(Exception):
    def __init__(self, sqlstate: str) -> None:
        super().__init__(QUOTED)
        self.sqlstate = sqlstate


@pytest.mark.asyncio
@pytest.mark.parametrize("sqlstate", ["23505", "57P01"])
async def test_error_log_names_the_cause_chain_and_sqlstate(
    sqlstate: str, caplog: pytest.LogCaptureFixture
) -> None:
    async def failed_query(event: Message) -> None:
        try:
            try:
                raise DriverError(sqlstate)
            except DriverError:
                raise KeyError(QUOTED)  # noqa: B904 - the implicit context is the point
        except KeyError as error:
            raise IntegrityError(QUOTED, {"body": QUOTED}, error) from error

    harness = build_harness()

    await feed(harness, message_update(), failed_query)

    (record,) = [item for item in caplog.records if item.levelno >= logging.ERROR]
    line = JsonFormatter().format(record)
    logged = json.loads(line)
    assert logged["cause_types"] == ["KeyError", "DriverError"]
    assert logged["sqlstate"] == sqlstate
    assert SECRET not in line
    assert "100200300" not in line


@pytest.mark.asyncio
async def test_cyclic_cause_chain_is_logged_once(caplog: pytest.LogCaptureFixture) -> None:
    async def cyclic(event: Message) -> None:
        first, second = RuntimeError(), ValueError()
        first.__cause__, second.__cause__ = second, first
        raise first

    harness = build_harness()

    async with asyncio.timeout(5):
        await feed(harness, message_update(), cyclic)

    (record,) = [item for item in caplog.records if item.levelno >= logging.ERROR]
    assert record.__dict__["cause_types"] == ["ValueError"]
    assert record.__dict__["sqlstate"] is None
    assert harness.texts() == [GENERIC_KZ]


@pytest.mark.asyncio
async def test_dropped_expired_answer_leaves_a_debug_line(
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def answer(callback: CallbackQuery) -> None:
        await callback.answer()

    harness = build_harness()
    harness.session.refusals[AnswerCallbackQuery] = bad_request(EXPIRED)
    caplog.set_level(logging.DEBUG, logger="terricon_events_bot.telegram.errors")

    await feed(harness, callback_update(), answer)

    (record,) = [
        item for item in caplog.records if item.name == "terricon_events_bot.telegram.errors"
    ]
    assert record.levelno == logging.DEBUG
    assert record.getMessage() == "Expired button query answer dropped"
