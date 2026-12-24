from __future__ import annotations

# ruff: noqa: RUF001 - assertions repeat the Russian admin UI texts.
import asyncio
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast
from unittest.mock import AsyncMock, Mock
from zoneinfo import ZoneInfo

import pytest
from aiogram import Bot, Dispatcher, Router
from aiogram.filters.callback_data import CallbackData
from aiogram.types import Message, Update
from test_telegram_flow import FakeTelegramSession, message_payload, telegram_user

from terricon_events_bot.application.admin import (
    AdminEndpointStatus,
    AdminService,
    AdminStatus,
    MissingConfirmation,
)
from terricon_events_bot.application.broadcasts import BroadcastDraft, BroadcastService
from terricon_events_bot.application.catalog import CatalogQuery, CatalogStateStore
from terricon_events_bot.application.feedback import FeedbackService, FeedbackTicketView
from terricon_events_bot.application.subscriptions import SubscriptionService
from terricon_events_bot.application.users import UserContext, UserService
from terricon_events_bot.domain.enums import (
    BroadcastAudience,
    BroadcastStatus,
    FeedbackAuthor,
    FeedbackKind,
    Locale,
    SourceTheme,
    SyncSource,
    TicketStatus,
)
from terricon_events_bot.infrastructure.assets import AssetResolver
from terricon_events_bot.infrastructure.models import User
from terricon_events_bot.localization import LocalizationCatalog
from terricon_events_bot.telegram.admin import AdminTelegramController, build_admin_router
from terricon_events_bot.telegram.callbacks import (
    AdminAction,
    AdminActionCallback,
    AdminTicketAction,
    AdminTicketCallback,
    BroadcastAction,
    BroadcastActionCallback,
    BroadcastAudienceCallback,
)
from terricon_events_bot.telegram.feedback import AiogramFeedbackGateway
from terricon_events_bot.telegram.middleware import UserContextMiddleware
from terricon_events_bot.telegram.rendering import ScreenRenderer
from terricon_events_bot.telegram.router import build_user_router
from terricon_events_bot.telegram.views import TelegramViews

PROJECT_ROOT = Path(__file__).resolve().parents[2]
ADMIN_CHAT_ID = -100500
PRIVATE_CHAT_ID = 100
FOREIGN_CHAT_ID = -200
WRONG_CHAT_TEXT = "Команда доступна только в личном чате с ботом или в админ-чате."


def build_application(
    tmp_path: Path,
    *,
    feedback: Mock,
    broadcasts: Mock,
    gateway: Mock,
    admin: Mock | None = None,
    is_admin: bool = True,
    fallback: Router | None = None,
) -> tuple[Dispatcher, Mock, Mock]:
    current_user = User(id=1, telegram_id=100, locale=Locale.RU, onboarding_completed=True)
    users = Mock(spec=UserService)
    users.resolve = AsyncMock(return_value=UserContext(current_user, is_admin=is_admin))
    renderer = Mock(spec=ScreenRenderer)
    renderer.render = AsyncMock(return_value=10)
    localizations = LocalizationCatalog.load(PROJECT_ROOT / "locales")
    views = TelegramViews(localizations, AssetResolver(tmp_path), timezone=ZoneInfo("Asia/Almaty"))
    middleware = UserContextMiddleware(cast(UserService, users), localizations)
    root = Router(name="application-test")
    root.message.outer_middleware(middleware)
    root.callback_query.outer_middleware(middleware)
    root.include_router(
        build_admin_router(
            AdminTelegramController(
                cast(Any, admin or Mock()),
                cast(FeedbackService, feedback),
                cast(BroadcastService, broadcasts),
                cast(Any, Mock()),
                cast(AiogramFeedbackGateway, gateway),
                cast(UserService, users),
                admin_chat_id=ADMIN_CHAT_ID,
            )
        )
    )
    root.include_router(
        fallback
        or build_user_router(
            cast(UserService, users),
            cast(SubscriptionService, Mock(spec=SubscriptionService)),
            cast(CatalogQuery, Mock(spec=CatalogQuery)),
            cast(CatalogStateStore, Mock(spec=CatalogStateStore)),
            cast(ScreenRenderer, renderer),
            views,
            cast(Any, Mock()),
        )
    )
    dispatcher = Dispatcher()
    dispatcher.include_router(root)
    return dispatcher, users, renderer


async def feed_text(
    dispatcher: Dispatcher, text: str, *, chat_id: int = PRIVATE_CHAT_ID
) -> FakeTelegramSession:
    message = message_payload(text=text)
    message["chat"] = chat_payload(chat_id)
    if not text.startswith("/"):
        del message["entities"]
    return await feed_update(dispatcher, {"message": message})


async def feed_callback(
    dispatcher: Dispatcher, data: CallbackData, *, chat_id: int
) -> FakeTelegramSession:
    message = message_payload()
    message["chat"] = chat_payload(chat_id)
    return await feed_update(
        dispatcher,
        {
            "callback_query": {
                "id": "callback-1",
                "from": telegram_user(),
                "chat_instance": "instance",
                "data": data.pack(),
                "message": message,
            }
        },
    )


def chat_payload(chat_id: int) -> dict[str, object]:
    return {"id": chat_id, "type": "private" if chat_id > 0 else "supergroup"}


async def feed_update(dispatcher: Dispatcher, event: dict[str, object]) -> FakeTelegramSession:
    session = FakeTelegramSession()
    bot = Bot("123456:abcdefghijklmnopqrstuvwxyzABCDE12345678", session=session)
    try:
        async with asyncio.timeout(5):
            await dispatcher.feed_update(
                bot,
                Update.model_validate({"update_id": 1, **event}, context={"bot": bot}),
            )
    finally:
        await dispatcher.storage.close()
        await dispatcher.fsm.events_isolation.close()
        await bot.session.close()
    return session


def admin_mocks(
    *, pending_ticket: int | None, draft: BroadcastDraft | None
) -> tuple[Mock, Mock, Mock]:
    feedback = Mock(spec=FeedbackService)
    feedback.pending_admin_reply = AsyncMock(return_value=pending_ticket)
    feedback.cancel_admin_reply = AsyncMock(return_value=pending_ticket is not None)
    broadcasts = Mock(spec=BroadcastService)
    broadcasts.active_draft = AsyncMock(return_value=draft)
    broadcasts.pending_draft = AsyncMock(return_value=draft)
    broadcasts.cancel = AsyncMock()
    broadcasts.set_body = AsyncMock()
    gateway = Mock(spec=AiogramFeedbackGateway)
    gateway.send_user_reply = AsyncMock(return_value=1)
    return feedback, broadcasts, gateway


@pytest.mark.asyncio
async def test_admin_command_is_not_sent_as_pending_ticket_reply(tmp_path: Path) -> None:
    feedback, broadcasts, gateway = admin_mocks(pending_ticket=7, draft=None)
    dispatcher, users, renderer = build_application(
        tmp_path, feedback=feedback, broadcasts=broadcasts, gateway=gateway
    )

    await feed_text(dispatcher, "/start")

    gateway.send_user_reply.assert_not_awaited()
    renderer.render.assert_awaited_once()
    users.resolve.assert_awaited_once()


@pytest.mark.asyncio
async def test_admin_command_is_not_used_as_broadcast_body(tmp_path: Path) -> None:
    draft = BroadcastDraft(
        broadcast_id=3,
        created_by_telegram_id=100,
        audience=BroadcastAudience.RU,
        bodies={},
        telegram_file_id=None,
        status=BroadcastStatus.DRAFT,
    )
    feedback, broadcasts, gateway = admin_mocks(pending_ticket=None, draft=draft)
    dispatcher, _, renderer = build_application(
        tmp_path, feedback=feedback, broadcasts=broadcasts, gateway=gateway
    )

    await feed_text(dispatcher, "/start")

    broadcasts.set_body.assert_not_awaited()
    renderer.render.assert_awaited_once()


@pytest.mark.asyncio
async def test_admin_cancel_drops_pending_reply_and_broadcast_draft(tmp_path: Path) -> None:
    draft = BroadcastDraft(
        broadcast_id=3,
        created_by_telegram_id=100,
        audience=BroadcastAudience.RU,
        bodies={},
        telegram_file_id=None,
        status=BroadcastStatus.DRAFT,
    )
    feedback, broadcasts, gateway = admin_mocks(pending_ticket=7, draft=draft)
    dispatcher, _, renderer = build_application(
        tmp_path, feedback=feedback, broadcasts=broadcasts, gateway=gateway
    )

    session = await feed_text(dispatcher, "/cancel")

    feedback.cancel_admin_reply.assert_awaited_once_with(1)
    broadcasts.cancel.assert_awaited_once_with(3)
    gateway.send_user_reply.assert_not_awaited()
    renderer.render.assert_not_awaited()
    assert len(session.methods) == 1


@pytest.mark.asyncio
async def test_status_shows_the_source_and_fallback_start() -> None:
    since = datetime(2030, 1, 10, 6, tzinfo=UTC)
    admin = Mock(spec=AdminService)
    admin.status = AsyncMock(
        return_value=AdminStatus(
            baseline_completed_at=since,
            last_full_success_at=since,
            endpoint_failures=1,
            endpoints=(
                AdminEndpointStatus(SyncSource.STAGE, Locale.KZ, None, None, 2, None, "timeout"),
                AdminEndpointStatus(
                    SyncSource.LEGACY,
                    Locale.RU,
                    SourceTheme.IT,
                    None,
                    0,
                    since,
                    None,
                ),
            ),
            pending_classifications=0,
            pending_outbox=0,
            unfinished_broadcasts=0,
            source=SyncSource.LEGACY,
            fallback_since=since,
        )
    )
    controller = AdminTelegramController(
        cast(AdminService, admin),
        cast(Any, Mock()),
        cast(Any, Mock()),
        cast(Any, Mock()),
        cast(Any, Mock()),
        cast(Any, Mock()),
        admin_chat_id=ADMIN_CHAT_ID,
    )

    text = await controller._status_text()

    assert f"Источник: резерв getAllEvents с {since}" in text
    assert "- stage/kz: нет данных; ошибок подряд 2" in text
    assert "- legacy/ru/it: нет данных" in text


def ticket_view(
    *bodies: str, status: TicketStatus = TicketStatus.AWAITING_ADMIN
) -> FeedbackTicketView:
    return FeedbackTicketView(
        ticket_id=7,
        user_id=2,
        telegram_id=200,
        locale=Locale.RU,
        kind=FeedbackKind.ERROR,
        status=status,
        feedback_blocked=False,
        display_name="Safe Name",
        username="safe_user",
        messages=tuple((FeedbackAuthor.USER, body, None) for body in bodies),
    )


def draft_waiting_for_body() -> BroadcastDraft:
    return BroadcastDraft(
        broadcast_id=3,
        created_by_telegram_id=100,
        audience=BroadcastAudience.RU,
        bodies={},
        telegram_file_id=None,
        status=BroadcastStatus.DRAFT,
    )


def sent_texts(session: FakeTelegramSession) -> list[str]:
    return [text for method in session.methods if (text := getattr(method, "text", None))]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "command",
    [
        "/admin",
        "/status",
        "/stats",
        "/sync",
        "/confirm_missing a1b2c3",
        "/reclassify 1",
        "/tickets",
        "/block 7",
        "/unblock 7",
        "/broadcast",
        "/cancel",
    ],
)
async def test_admin_command_is_refused_in_a_foreign_chat(tmp_path: Path, command: str) -> None:
    feedback, broadcasts, gateway = admin_mocks(pending_ticket=7, draft=draft_waiting_for_body())
    dispatcher, _, _ = build_application(
        tmp_path, feedback=feedback, broadcasts=broadcasts, gateway=gateway
    )

    session = await feed_text(dispatcher, command, chat_id=FOREIGN_CHAT_ID)

    assert sent_texts(session) == [WRONG_CHAT_TEXT]
    assert feedback.method_calls == []
    assert broadcasts.method_calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("command", "expected", "result", "reply"),
    [
        ("a1b2c3", "a1b2c3", MissingConfirmation(12, "a1b2c3", True), "Подтверждено событий: 12."),
        ("a1b2c3", "a1b2c3", MissingConfirmation(0, None, False), "Подтверждать нечего"),
        ("A1B2C3", "a1b2c3", MissingConfirmation(20, "d4e5f6", False), "Ничего не подтверждено."),
        ("", None, MissingConfirmation(20, "d4e5f6", False), "Ничего не подтверждено."),
        ("20", "20", MissingConfirmation(20, "d4e5f6", False), "Ничего не подтверждено."),
    ],
)
async def test_confirm_missing_passes_the_code_and_reports_the_result(
    tmp_path: Path,
    command: str,
    expected: str | None,
    result: MissingConfirmation,
    reply: str,
) -> None:
    feedback, broadcasts, gateway = admin_mocks(pending_ticket=None, draft=None)
    admin = Mock(spec=AdminService)
    admin.confirm_missing = AsyncMock(return_value=result)
    dispatcher, _, _ = build_application(
        tmp_path, feedback=feedback, broadcasts=broadcasts, gateway=gateway, admin=admin
    )

    session = await feed_text(
        dispatcher, f"/confirm_missing {command}".strip(), chat_id=ADMIN_CHAT_ID
    )

    (text,) = sent_texts(session)
    assert text.startswith(reply)
    assert text.endswith("/confirm_missing d4e5f6") is (result.count == 20)
    admin.confirm_missing.assert_awaited_once_with(expected)


@pytest.mark.asyncio
async def test_confirm_missing_is_refused_for_a_regular_user(tmp_path: Path) -> None:
    feedback, broadcasts, gateway = admin_mocks(pending_ticket=None, draft=None)
    admin = Mock(spec=AdminService)
    admin.confirm_missing = AsyncMock()
    dispatcher, _, _ = build_application(
        tmp_path,
        feedback=feedback,
        broadcasts=broadcasts,
        gateway=gateway,
        admin=admin,
        is_admin=False,
    )

    await feed_text(dispatcher, "/confirm_missing a1b2c3")

    admin.confirm_missing.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "data",
    [
        AdminActionCallback(action=AdminAction.TICKETS),
        AdminActionCallback(action=AdminAction.BROADCAST),
        AdminTicketCallback(ticket_id=7, action=AdminTicketAction.VIEW),
        AdminTicketCallback(ticket_id=7, action=AdminTicketAction.REPLY),
        BroadcastAudienceCallback(audience=BroadcastAudience.RU),
        BroadcastActionCallback(broadcast_id=3, action=BroadcastAction.CONFIRM),
    ],
)
async def test_admin_button_is_refused_in_a_foreign_chat(
    tmp_path: Path, data: CallbackData
) -> None:
    feedback, broadcasts, gateway = admin_mocks(pending_ticket=None, draft=None)
    dispatcher, _, _ = build_application(
        tmp_path, feedback=feedback, broadcasts=broadcasts, gateway=gateway
    )

    session = await feed_callback(dispatcher, data, chat_id=FOREIGN_CHAT_ID)

    assert sent_texts(session) == [WRONG_CHAT_TEXT]
    assert feedback.method_calls == []
    assert broadcasts.method_calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("chat_id", [PRIVATE_CHAT_ID, ADMIN_CHAT_ID])
async def test_ticket_buttons_work_in_allowed_chats(tmp_path: Path, chat_id: int) -> None:
    feedback, broadcasts, gateway = admin_mocks(pending_ticket=None, draft=None)
    feedback.ticket = AsyncMock(return_value=ticket_view("Broken"))
    feedback.close = AsyncMock(return_value=True)
    gateway.notify_closed = AsyncMock()
    gateway.ticket_keyboard = AiogramFeedbackGateway.ticket_keyboard
    dispatcher, _, _ = build_application(
        tmp_path, feedback=feedback, broadcasts=broadcasts, gateway=gateway
    )

    for action in (AdminTicketAction.REPLY, AdminTicketAction.CLOSE, AdminTicketAction.BLOCK):
        # feed_update closes the dispatcher storage, which is reusable for memory storage.
        session = await feed_callback(
            dispatcher, AdminTicketCallback(ticket_id=7, action=action), chat_id=chat_id
        )
        assert WRONG_CHAT_TEXT not in sent_texts(session)

    feedback.begin_admin_reply.assert_awaited_once_with(1, 7, chat_id)
    feedback.close.assert_awaited_once_with(7)
    feedback.set_blocked.assert_awaited_once_with(7, blocked=True, admin_telegram_id=100)


@pytest.mark.asyncio
async def test_broadcast_button_in_admin_chat_asks_for_audience(tmp_path: Path) -> None:
    feedback, broadcasts, gateway = admin_mocks(pending_ticket=None, draft=None)
    dispatcher, _, _ = build_application(
        tmp_path, feedback=feedback, broadcasts=broadcasts, gateway=gateway
    )

    session = await feed_callback(
        dispatcher, AdminActionCallback(action=AdminAction.BROADCAST), chat_id=ADMIN_CHAT_ID
    )

    assert "Выберите аудиторию рассылки." in sent_texts(session)


@pytest.mark.asyncio
@pytest.mark.parametrize("chat_id", [PRIVATE_CHAT_ID, ADMIN_CHAT_ID])
async def test_broadcast_draft_belongs_to_the_chat_where_it_was_started(
    tmp_path: Path, chat_id: int
) -> None:
    feedback, broadcasts, gateway = admin_mocks(pending_ticket=None, draft=None)
    broadcasts.create_draft = AsyncMock(return_value=draft_waiting_for_body())
    fallback, handled = fallback_router()
    dispatcher, _, _ = build_application(
        tmp_path, feedback=feedback, broadcasts=broadcasts, gateway=gateway, fallback=fallback
    )

    await feed_callback(
        dispatcher, BroadcastAudienceCallback(audience=BroadcastAudience.RU), chat_id=chat_id
    )
    await feed_text(dispatcher, "just talking", chat_id=chat_id)

    broadcasts.create_draft.assert_awaited_once_with(100, BroadcastAudience.RU, chat_id=chat_id)
    broadcasts.pending_draft.assert_awaited_once_with(100, chat_id)
    broadcasts.set_body.assert_not_awaited()
    handled.assert_awaited_once_with(chat_id)


@pytest.mark.asyncio
async def test_non_admin_gets_the_previous_refusal_in_any_chat(tmp_path: Path) -> None:
    feedback, broadcasts, gateway = admin_mocks(pending_ticket=None, draft=None)
    dispatcher, _, _ = build_application(
        tmp_path, feedback=feedback, broadcasts=broadcasts, gateway=gateway, is_admin=False
    )

    session = await feed_text(dispatcher, "/tickets", chat_id=FOREIGN_CHAT_ID)

    assert sent_texts(session) == ["Команда доступна только администраторам."]


def fallback_router() -> tuple[Router, AsyncMock]:
    handler = AsyncMock()
    router = Router(name="fallback")

    async def handle(message: Message) -> None:
        await handler(message.chat.id)

    router.message.register(handle)
    return router, handler


@pytest.mark.asyncio
async def test_foreign_chat_message_is_not_a_reply_or_broadcast_body(tmp_path: Path) -> None:
    feedback, broadcasts, gateway = admin_mocks(pending_ticket=7, draft=draft_waiting_for_body())
    feedback.ticket = AsyncMock(return_value=ticket_view("Broken"))
    fallback, handled = fallback_router()
    dispatcher, _, _ = build_application(
        tmp_path, feedback=feedback, broadcasts=broadcasts, gateway=gateway, fallback=fallback
    )

    session = await feed_text(dispatcher, "private talk", chat_id=FOREIGN_CHAT_ID)

    handled.assert_awaited_once_with(FOREIGN_CHAT_ID)
    gateway.send_user_reply.assert_not_awaited()
    broadcasts.set_body.assert_not_awaited()
    assert session.methods == []


@pytest.mark.asyncio
async def test_reply_is_delivered_from_the_chat_of_the_reply_mode(tmp_path: Path) -> None:
    feedback, broadcasts, gateway = admin_mocks(pending_ticket=7, draft=None)
    feedback.ticket = AsyncMock(return_value=ticket_view("Broken"))
    dispatcher, _, _ = build_application(
        tmp_path, feedback=feedback, broadcasts=broadcasts, gateway=gateway
    )

    await feed_text(dispatcher, "Please retry", chat_id=ADMIN_CHAT_ID)

    feedback.pending_admin_reply.assert_awaited_once_with(1, ADMIN_CHAT_ID)
    gateway.send_user_reply.assert_awaited_once_with(200, Locale.RU, "Please retry")


@pytest.mark.asyncio
@pytest.mark.parametrize("ticket", [None, ticket_view("Old", status=TicketStatus.CLOSED)])
async def test_reply_mode_for_an_unavailable_ticket_is_dropped(
    tmp_path: Path, ticket: FeedbackTicketView | None
) -> None:
    feedback, broadcasts, gateway = admin_mocks(pending_ticket=7, draft=None)
    feedback.ticket = AsyncMock(return_value=ticket)
    fallback, handled = fallback_router()
    dispatcher, _, _ = build_application(
        tmp_path, feedback=feedback, broadcasts=broadcasts, gateway=gateway, fallback=fallback
    )

    session = await feed_text(dispatcher, "hello")

    feedback.cancel_admin_reply.assert_awaited_once_with(1, ticket_id=7)
    handled.assert_awaited_once_with(PRIVATE_CHAT_ID)
    gateway.send_user_reply.assert_not_awaited()
    assert session.methods == []


def utf16_units(value: str) -> int:
    return len(value.encode("utf-16-le")) // 2


HIDDEN = "… ранние сообщения скрыты"


def test_long_ticket_text_drops_the_oldest_messages() -> None:
    bodies = [f"message {number} " + "😀" * 700 for number in range(5)]

    text = AdminTelegramController._ticket_text(ticket_view(*bodies))

    lines = text.split("\n")
    assert lines[0] == "Обращение #7"
    assert lines[4] == "Username: @safe_user"
    assert lines[6] == HIDDEN
    assert lines[7:] == [f"Пользователь: {body}" for body in bodies[-2:]]
    assert utf16_units(text) <= 4096


def test_oversized_last_message_loses_its_beginning() -> None:
    body = "start" + "😀" * 2500 + "finish"

    text = AdminTelegramController._ticket_text(ticket_view("first", body))

    lines = text.split("\n")
    assert lines[0] == "Обращение #7"
    assert lines[6] == HIDDEN
    assert lines[7].startswith("Пользователь: …😀")
    assert lines[7].endswith("😀finish")
    assert len(lines) == 8
    assert 4094 <= utf16_units(text) <= 4096


def test_single_oversized_message_keeps_its_end_and_photo_note() -> None:
    view = ticket_view()
    body = "start" + "x" * 5000 + "finish"
    view = replace(view, messages=((FeedbackAuthor.USER, body, "file-id"),))

    text = AdminTelegramController._ticket_text(view)

    assert HIDDEN not in text
    assert "\nПользователь: …x" in text
    assert text.endswith("finish\nФото приложено.")
    assert utf16_units(text) == 4096


@pytest.mark.asyncio
async def test_photo_after_the_ticket_is_gone_is_not_demanded_as_text(tmp_path: Path) -> None:
    feedback, broadcasts, gateway = admin_mocks(pending_ticket=7, draft=None)
    feedback.ticket = AsyncMock(return_value=None)
    fallback, handled = fallback_router()
    dispatcher, _, _ = build_application(
        tmp_path, feedback=feedback, broadcasts=broadcasts, gateway=gateway, fallback=fallback
    )
    message = message_payload()
    message["photo"] = [{"file_id": "photo", "file_unique_id": "u", "width": 1, "height": 1}]

    session = await feed_update(dispatcher, {"message": message})

    feedback.cancel_admin_reply.assert_awaited_once_with(1, ticket_id=7)
    handled.assert_awaited_once_with(PRIVATE_CHAT_ID)
    assert session.methods == []
