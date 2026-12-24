from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any, cast
from unittest.mock import Mock

import pytest
from aiogram.dispatcher.event.bases import SkipHandler
from aiogram.types import Message
from sqlalchemy import event, func, select, text, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from terricon_events_bot.application.broadcasts import BroadcastService
from terricon_events_bot.application.feedback import (
    Clock,
    FeedbackBlockedError,
    FeedbackRateLimitedError,
    FeedbackService,
    FeedbackStateError,
    FeedbackTicketView,
)
from terricon_events_bot.application.subscriptions import SubscriptionMode, SubscriptionService
from terricon_events_bot.application.users import UserService
from terricon_events_bot.domain.enums import (
    AccessMode,
    BroadcastAudience,
    BroadcastStatus,
    FeedbackKind,
    Locale,
    TicketStatus,
)
from terricon_events_bot.infrastructure.database import create_engine, create_session_factory
from terricon_events_bot.infrastructure.models import (
    Broadcast,
    BroadcastDelivery,
    FeedbackMessage,
    FeedbackTicket,
    FsmState,
    SubscriptionSettings,
    User,
)
from terricon_events_bot.telegram.admin import AdminTelegramController

pytestmark = pytest.mark.postgres


class FrozenClock:
    def __init__(self, current: datetime) -> None:
        self.current = current

    def now(self) -> datetime:
        return self.current


@pytest.fixture
async def feedback_database(
    migrated_database_url: str,
) -> AsyncIterator[tuple[AsyncEngine, async_sessionmaker[AsyncSession]]]:
    engine = create_engine(migrated_database_url)
    async with engine.begin() as connection:
        await connection.execute(text("TRUNCATE TABLE users RESTART IDENTITY CASCADE"))
    try:
        yield engine, create_session_factory(engine)
    finally:
        async with engine.begin() as connection:
            await connection.execute(text("TRUNCATE TABLE users RESTART IDENTITY CASCADE"))
        await engine.dispose()


async def add_user(session_factory: async_sessionmaker[AsyncSession], telegram_id: int) -> int:
    async with session_factory() as session:
        async with session.begin():
            user = User(
                telegram_id=telegram_id,
                display_name="Safe Name",
                username="safe_user",
                locale=Locale.RU,
                access_granted=True,
                onboarding_completed=True,
            )
            session.add(user)
            await session.flush()
            return user.id


@pytest.mark.asyncio
async def test_feedback_wizard_rate_limit_block_and_two_way_dialogue(
    feedback_database: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    _, session_factory = feedback_database
    user_id = await add_user(session_factory, 7_100_001)
    admin_id = await add_user(session_factory, 7_100_002)
    clock = FrozenClock(datetime(2030, 1, 1, 12, tzinfo=UTC))
    service = FeedbackService(session_factory, clock=cast(Clock, clock))

    await service.begin(user_id, FeedbackKind.ERROR)
    await service.set_text(user_id, "Broken screen")
    preview = await service.set_photo(user_id, "photo-file-id")
    notification = await service.confirm(user_id)

    assert preview.state == "preview"
    assert notification.body == "Broken screen"
    assert notification.telegram_file_id == "photo-file-id"
    await service.attach_admin_message(notification.ticket_id, -100500, 77)

    await service.begin_admin_reply(admin_id, notification.ticket_id, -100500)
    assert await service.pending_admin_reply(admin_id, -100500) == notification.ticket_id
    await service.complete_admin_reply(admin_id, notification.ticket_id, "Please retry", 88)
    reply = await service.add_user_reply(user_id, body="It works now")
    assert reply.continuation

    for kind in (FeedbackKind.IDEA, FeedbackKind.OTHER):
        await service.begin(user_id, kind)
        await service.set_text(user_id, f"Ticket {kind.value}")
        await service.set_photo(user_id, None)
        await service.confirm(user_id)

    await service.begin(user_id, FeedbackKind.ERROR)
    await service.set_text(user_id, "Fourth ticket")
    await service.set_photo(user_id, None)
    with pytest.raises(FeedbackRateLimitedError):
        await service.confirm(user_id)

    await service.set_blocked(
        notification.ticket_id,
        blocked=True,
        admin_telegram_id=7_100_002,
    )
    with pytest.raises(FeedbackBlockedError):
        await service.begin(user_id, FeedbackKind.OTHER)

    ticket = await service.ticket(notification.ticket_id)
    assert ticket is not None
    assert ticket.status is TicketStatus.AWAITING_ADMIN
    assert len(ticket.messages) == 3


@pytest.mark.asyncio
async def test_closing_ticket_is_idempotent_and_clears_pending_admin_reply(
    feedback_database: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    _, session_factory = feedback_database
    user_id = await add_user(session_factory, 7_100_006)
    admin_id = await add_user(session_factory, 7_100_007)
    service = FeedbackService(session_factory)
    await service.begin(user_id, FeedbackKind.ERROR)
    await service.set_text(user_id, "Close once")
    await service.set_photo(user_id, None)
    notification = await service.confirm(user_id)
    await service.begin_admin_reply(admin_id, notification.ticket_id, -100500)

    first = await service.close(notification.ticket_id)
    second = await service.close(notification.ticket_id)

    assert first is True
    assert second is False
    assert await service.pending_admin_reply(admin_id, -100500) is None


@pytest.mark.asyncio
async def test_feedback_cleanup_and_profile_deletion_remove_private_data(
    feedback_database: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    _, session_factory = feedback_database
    user_id = await add_user(session_factory, 7_100_003)
    clock = FrozenClock(datetime(2030, 1, 1, 12, tzinfo=UTC))
    service = FeedbackService(session_factory, clock=cast(Clock, clock))
    await service.begin(user_id, FeedbackKind.OTHER)
    await service.set_text(user_id, "Private text")
    await service.set_photo(user_id, "private-file-id")
    notification = await service.confirm(user_id)
    await service.close(notification.ticket_id)
    clock.current += timedelta(days=91)

    assert await service.cleanup(90) == 1

    await service.begin(user_id, FeedbackKind.IDEA)
    await service.set_text(user_id, "Delete me")
    await service.set_photo(user_id, None)
    await service.confirm(user_id)
    await service.begin(user_id, FeedbackKind.ERROR)
    await SubscriptionService(session_factory).replace(user_id, SubscriptionMode.ALL)
    broadcast_service = BroadcastService(session_factory)
    broadcast = await broadcast_service.create_draft(
        7_100_099, BroadcastAudience.RU, chat_id=7_100_099
    )
    await broadcast_service.set_body(broadcast.broadcast_id, Locale.RU, "Service message")
    await broadcast_service.confirm(broadcast.broadcast_id)
    users = UserService(
        session_factory,
        access_mode=AccessMode.PUBLIC,
        allowed_telegram_ids=frozenset(),
        admin_telegram_ids=frozenset({7_100_099}),
    )
    await users.delete_profile(user_id)

    async with session_factory() as session:
        stored_broadcast = await session.get(Broadcast, broadcast.broadcast_id)
        assert await session.get(User, user_id) is None
        assert await session.scalar(select(func.count()).select_from(FeedbackTicket)) == 0
        assert await session.scalar(select(func.count()).select_from(FeedbackMessage)) == 0
        assert await session.scalar(select(func.count()).select_from(FsmState)) == 0
        assert await session.scalar(select(func.count()).select_from(SubscriptionSettings)) == 0
        assert await session.scalar(select(func.count()).select_from(BroadcastDelivery)) == 0
        assert stored_broadcast is not None
        assert stored_broadcast.status is BroadcastStatus.COMPLETED
        assert stored_broadcast.total_count == 0


@pytest.mark.asyncio
async def test_user_reply_requires_ticket_waiting_for_user(
    feedback_database: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    _, session_factory = feedback_database
    user_id = await add_user(session_factory, 7_100_004)
    service = FeedbackService(session_factory)

    with pytest.raises(FeedbackStateError):
        await service.add_user_reply(user_id, body="Unexpected")


@pytest.mark.asyncio
async def test_open_ticket_list_uses_two_batched_queries(
    feedback_database: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    engine, session_factory = feedback_database
    user_id = await add_user(session_factory, 7_100_005)
    service = FeedbackService(session_factory)
    for kind in (FeedbackKind.ERROR, FeedbackKind.IDEA):
        await service.begin(user_id, kind)
        await service.set_text(user_id, f"Ticket {kind.value}")
        await service.set_photo(user_id, None)
        await service.confirm(user_id)

    statements: list[str] = []

    def track_query(*args: object) -> None:
        statements.append(str(args[2]))

    event.listen(engine.sync_engine, "before_cursor_execute", track_query)
    try:
        tickets = await service.list_open()
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", track_query)

    assert len(tickets) == 2
    assert len(statements) == 2
    assert all(len(ticket.messages) == 1 for ticket in tickets)


@pytest.mark.asyncio
async def test_admin_reply_mode_is_bound_to_its_chat(
    feedback_database: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    _, session_factory = feedback_database
    user_id = await add_user(session_factory, 7_100_008)
    admin_id = await add_user(session_factory, 7_100_009)
    service = FeedbackService(session_factory)
    await service.begin(user_id, FeedbackKind.ERROR)
    await service.set_text(user_id, "Bound to chat")
    await service.set_photo(user_id, None)
    notification = await service.confirm(user_id)

    await service.begin_admin_reply(admin_id, notification.ticket_id, -100500)
    assert await service.pending_admin_reply(admin_id, 7_100_009) is None
    assert await service.pending_admin_reply(admin_id, -100500) == notification.ticket_id

    await service.begin_admin_reply(admin_id, notification.ticket_id, 7_100_009)
    assert await service.pending_admin_reply(admin_id, -100500) is None
    assert await service.pending_admin_reply(admin_id, 7_100_009) == notification.ticket_id


@pytest.mark.asyncio
async def test_admin_reply_mode_without_a_chat_is_deleted(
    feedback_database: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    _, session_factory = feedback_database
    admin_id = await add_user(session_factory, 7_100_010)
    async with session_factory() as session:
        async with session.begin():
            session.add(
                FsmState(user_id=admin_id, scope="admin_reply", state="text", data={"ticket_id": 1})
            )
    service = FeedbackService(session_factory)

    assert await service.pending_admin_reply(admin_id, -100500) is None

    async with session_factory() as session:
        assert await session.scalar(select(func.count()).select_from(FsmState)) == 0


async def open_ticket(service: FeedbackService, user_id: int, body: str) -> int:
    await service.begin(user_id, FeedbackKind.ERROR)
    await service.set_text(user_id, body)
    await service.set_photo(user_id, None)
    return (await service.confirm(user_id)).ticket_id


async def wait_until_blocked(session_factory: async_sessionmaker[AsyncSession]) -> None:
    while True:
        async with session_factory() as observer:
            if await observer.scalar(
                text(
                    "SELECT count(*) FROM pg_stat_activity "
                    "WHERE datname = current_database() AND wait_event_type = 'Lock'"
                )
            ):
                return
        await asyncio.sleep(0.02)


@pytest.mark.asyncio
async def test_clearing_an_old_reply_mode_keeps_the_one_that_replaced_it(
    feedback_database: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    _, session_factory = feedback_database
    user_id = await add_user(session_factory, 7_100_011)
    admin_id = await add_user(session_factory, 7_100_012)
    service = FeedbackService(session_factory)
    ticket_id = await open_ticket(service, user_id, "Fresh mode")
    async with session_factory() as session:
        async with session.begin():
            session.add(
                FsmState(user_id=admin_id, scope="admin_reply", state="text", data={"ticket_id": 1})
            )

    # "Reply" is pressed again: begin_admin_reply has replaced the row, but not committed yet,
    # so the message handler still reads the old one.
    async with session_factory() as reply:
        async with reply.begin():
            await reply.execute(
                update(FsmState).values(data={"ticket_id": ticket_id, "chat_id": -100500})
            )
            pending = asyncio.create_task(service.pending_admin_reply(admin_id, -100500))
            await asyncio.wait_for(wait_until_blocked(session_factory), timeout=10)
    await asyncio.wait_for(pending, timeout=10)

    assert await service.pending_admin_reply(admin_id, -100500) == ticket_id


@pytest.mark.asyncio
async def test_closed_ticket_does_not_reset_a_reply_mode_started_for_another_one(
    feedback_database: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    _, session_factory = feedback_database
    user_id = await add_user(session_factory, 7_100_013)
    admin_id = await add_user(session_factory, 7_100_014)

    class RacingFeedbackService(FeedbackService):
        """The first ticket is closed, and "Reply" to the second one is pressed, right
        after the message handler has read the reply mode of the first one."""

        async def ticket(self, ticket_id: int) -> FeedbackTicketView | None:
            await self.close(ticket_id)
            view = await super().ticket(ticket_id)
            await self.begin_admin_reply(admin_id, second, -100500)
            return view

    service = RacingFeedbackService(session_factory)
    first = await open_ticket(service, user_id, "First")
    second = await open_ticket(service, user_id, "Second")
    await service.begin_admin_reply(admin_id, first, -100500)
    controller = AdminTelegramController(
        cast(Any, Mock()),
        service,
        *(cast(Any, Mock()) for _ in range(4)),
        admin_chat_id=-100500,
    )
    message = Mock(spec=Message, text="Answer")
    message.chat = Mock(id=-100500)

    with pytest.raises(SkipHandler):
        await controller.handle_message(
            cast(Message, message), User(id=admin_id, telegram_id=7_100_014), True
        )

    assert await service.pending_admin_reply(admin_id, -100500) == second
