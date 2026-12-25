from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import pytest
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from test_delivery_service import (
    ADDRESS,
    QUIET_HOURS,
    FakeGateway,
    FrozenClock,
    add_change,
    add_event,
    add_user,
    delivery_database,
    delivery_worker,
    outbox_service,
)

from terricon_events_bot.application.attendance import AttendanceService
from terricon_events_bot.application.clock import Clock
from terricon_events_bot.application.notifications import (
    DeliveryBatchResult,
    EventButton,
    ReminderService,
    TelegramSendError,
)
from terricon_events_bot.application.subscriptions import SubscriptionMode
from terricon_events_bot.application.users import UserService
from terricon_events_bot.domain.enums import (
    AccessMode,
    DeliveryStatus,
    EventState,
    Locale,
    NotificationType,
)
from terricon_events_bot.infrastructure.models import (
    Event,
    EventLocalization,
    NotificationOutbox,
    User,
)

__all__ = ["delivery_database"]

pytestmark = pytest.mark.postgres
Database = tuple[AsyncEngine, async_sessionmaker[AsyncSession]]

DAY_BEFORE = timedelta(days=1)
HOUR_BEFORE = timedelta(hours=1)
SECOND = timedelta(seconds=1)
AFTERNOON = datetime(2030, 1, 10, 10, tzinfo=UTC)  # 15:00 Almaty
EARLY = datetime(2030, 1, 10, 3, 30, tzinfo=UTC)  # 08:30 Almaty, quiet hours end at 09:00
QUIET_END = datetime(2030, 1, 9, 4, tzinfo=UTC)  # 09:00 Almaty of the day before


class Bot:
    """The notification job of the bot with a clock and Telegram of its own."""

    def __init__(self, database: Database, now: datetime) -> None:
        self.sessions = database[1]
        self.clock = FrozenClock(now)
        self.gateway = FakeGateway()
        clock = cast(Clock, self.clock)
        self.attendance = AttendanceService(self.sessions, clock=clock)
        self.reminders = ReminderService(self.sessions, QUIET_HOURS, clock=clock)

    async def user(self, telegram_id: int = 4700001, locale: Locale = Locale.RU) -> int:
        user_id = await add_user(self.sessions, telegram_id, SubscriptionMode.NONE)
        await self.change(User, user_id, locale=locale)
        return user_id

    async def marked_event(self, user_id: int, starts_at: datetime, source_id: int = 1) -> int:
        event_id = await add_event(self.sessions, source_id, f"Event {source_id}", starts_at)
        await self.attendance.set(user_id, event_id, going=True)
        return event_id

    async def change(self, model: type[Any], row_id: int, **values: object) -> None:
        async with self.sessions() as session:
            async with session.begin():
                await session.execute(update(model).where(model.id == row_id).values(**values))

    async def run(self, now: datetime | None = None) -> list[str]:
        """Run the job at ``now``; return the messages it sent."""
        if now is not None:
            self.clock.current = now
        before = len(self.gateway.calls)
        await self.reminders.enqueue_due()
        await self.deliver()
        return [message for _, message in self.gateway.calls[before:]]

    async def deliver(self) -> DeliveryBatchResult:
        return await delivery_worker(self.sessions, self.gateway, self.clock).run_batch()

    async def statuses(self) -> list[DeliveryStatus]:
        async with self.sessions() as session:
            return list(
                await session.scalars(
                    select(NotificationOutbox.status).order_by(NotificationOutbox.id)
                )
            )


async def test_both_reminders_come_once_at_their_time(delivery_database: Database) -> None:
    bot = Bot(delivery_database, AFTERNOON - timedelta(days=3))
    event_id = await bot.marked_event(await bot.user(), AFTERNOON)
    await bot.change(
        Event,
        event_id,
        address="пр. Бухар Жырау 53",
        event_format="offline",
        registration_url="https://share.kz/abc",
    )

    assert await bot.run(AFTERNOON - DAY_BEFORE - SECOND) == []
    (day,) = await bot.run(AFTERNOON - DAY_BEFORE)
    assert await bot.run(AFTERNOON - HOUR_BEFORE - SECOND) == []
    (hour,) = await bot.run(AFTERNOON - HOUR_BEFORE)
    assert await bot.run(AFTERNOON - SECOND) == []
    assert await bot.run(AFTERNOON + SECOND) == []

    assert day == (
        "⏰ Напоминание: завтра, 15:00\n\n"
        "• Event 1\n📅 10.01.2030 15:00\n💻 Офлайн\n📍 пр. Бухар Жырау 53\n"
        "🔗 https://share.kz/abc"
    )
    assert hour.startswith("⏰ Скоро начало: сегодня, 15:00\n\n• Event 1\n")
    assert bot.gateway.buttons == [(EventButton(event_id, "📋 Открыть в боте"),)] * 2
    assert await bot.statuses() == [DeliveryStatus.SENT] * 2


async def test_quiet_hours_hold_everything_but_the_reminder_an_hour_before(
    delivery_database: Database,
) -> None:
    bot = Bot(delivery_database, EARLY - timedelta(days=3))
    user_id = await bot.user()
    await bot.marked_event(user_id, EARLY, 1)
    other = await bot.marked_event(user_id, EARLY + DAY_BEFORE, 2)

    assert await bot.run(EARLY - DAY_BEFORE) == []
    (delayed,) = await bot.run(QUIET_END)
    assert delayed.startswith("⏰ Напоминание: завтра, 08:30\n\n• Event 1\n")

    # At 07:30 a digest and the other reminder wait, the one an hour before does not.
    bot.clock.current = EARLY - HOUR_BEFORE
    await add_change(bot.sessions, other, 2, NotificationType.IMPORTANT_CHANGE, change_data=ADDRESS)
    await outbox_service(bot.sessions, bot.clock).materialize()
    (night,) = await bot.run()
    assert night.startswith("⏰ Скоро начало: сегодня, 08:30\n\n• Event 1\n")
    assert await bot.run(EARLY) == []
    assert len(await bot.run(QUIET_END + DAY_BEFORE)) == 2


@pytest.mark.parametrize(
    ("before_start", "expected"),
    [
        (DAY_BEFORE, 2),
        (DAY_BEFORE - SECOND, 1),
        (HOUR_BEFORE, 1),
        (HOUR_BEFORE - SECOND, 0),
    ],
)
async def test_reminder_whose_time_passed_before_the_mark_is_not_sent(
    delivery_database: Database, before_start: timedelta, expected: int
) -> None:
    bot = Bot(delivery_database, AFTERNOON - before_start)
    await bot.marked_event(await bot.user(), AFTERNOON)

    messages = await bot.run()
    messages += await bot.run(max(bot.clock.current, AFTERNOON - HOUR_BEFORE))
    messages += await bot.run(AFTERNOON - SECOND)

    assert len(messages) == expected


async def test_removed_mark_stops_a_reminder_that_is_already_queued(
    delivery_database: Database,
) -> None:
    bot = Bot(delivery_database, EARLY - timedelta(days=3))
    removed, marked_again = await bot.user(), await bot.user(4700002)
    event_id = await bot.marked_event(removed, EARLY)
    await bot.attendance.set(marked_again, event_id, going=True)
    assert await bot.run(EARLY - DAY_BEFORE) == []

    await bot.attendance.set(removed, event_id, going=False)
    await bot.attendance.set(marked_again, event_id, going=False)
    bot.clock.advance(SECOND)
    await bot.attendance.set(marked_again, event_id, going=True)

    assert await bot.run(QUIET_END) == []
    assert await bot.statuses() == [DeliveryStatus.SKIPPED] * 2
    assert len(await bot.run(EARLY - HOUR_BEFORE)) == 1


async def test_moved_event_is_reminded_of_by_its_new_date_only(
    delivery_database: Database,
) -> None:
    bot = Bot(delivery_database, EARLY - timedelta(days=3))
    event_id = await bot.marked_event(await bot.user(), EARLY)
    assert await bot.run(EARLY - DAY_BEFORE) == []  # queued until the end of quiet hours

    await bot.change(Event, event_id, starts_at=AFTERNOON + timedelta(days=2))
    assert await bot.run(QUIET_END) == []
    assert await bot.run(EARLY - HOUR_BEFORE) == []
    (day,) = await bot.run(AFTERNOON + timedelta(days=1))
    assert "📅 12.01.2030 15:00" in day

    # Moved away and back: the reminder of this date has been sent already.
    await bot.change(Event, event_id, starts_at=AFTERNOON + timedelta(days=5))
    assert await bot.run() == []
    await bot.change(Event, event_id, starts_at=AFTERNOON + timedelta(days=2))
    assert await bot.run() == []
    assert len(await bot.run(AFTERNOON + timedelta(days=2) - HOUR_BEFORE)) == 1


async def test_small_move_during_quiet_hours_leaves_one_reminder(
    delivery_database: Database,
) -> None:
    bot = Bot(delivery_database, EARLY - timedelta(days=3))
    event_id = await bot.marked_event(await bot.user(), EARLY)
    assert await bot.run(EARLY - DAY_BEFORE) == []

    await bot.change(Event, event_id, starts_at=EARLY + timedelta(minutes=15))

    (message,) = await bot.run(QUIET_END)
    assert message.startswith("⏰ Напоминание: завтра, 08:45")
    assert await bot.statuses() == [DeliveryStatus.SKIPPED, DeliveryStatus.SENT]


async def test_event_moved_back_is_reminded_of_once(delivery_database: Database) -> None:
    bot = Bot(delivery_database, EARLY - timedelta(days=3))
    event_id = await bot.marked_event(await bot.user(), EARLY)
    assert await bot.run(EARLY - DAY_BEFORE) == []
    await bot.change(Event, event_id, starts_at=EARLY + timedelta(days=5))
    assert await bot.run(QUIET_END) == []
    assert await bot.statuses() == [DeliveryStatus.SKIPPED]

    await bot.change(Event, event_id, starts_at=EARLY)

    (message,) = await bot.run(QUIET_END + timedelta(hours=1))
    assert message.startswith("⏰ Напоминание: завтра, 08:30")
    assert await bot.run(QUIET_END + timedelta(hours=2)) == []
    assert await bot.statuses() == [DeliveryStatus.SENT]


async def test_cancelled_event_and_unreachable_user_get_no_reminder(
    delivery_database: Database,
) -> None:
    bot = Bot(delivery_database, EARLY - timedelta(days=3))
    event_id = await bot.marked_event(await bot.user(), EARLY)
    gone = await bot.user(4700002)
    await bot.marked_event(gone, EARLY, 2)
    await bot.change(User, gone, is_active=False)
    await bot.run(EARLY - DAY_BEFORE)
    assert await bot.statuses() == [DeliveryStatus.PENDING]

    await bot.change(Event, event_id, is_available=False, state=EventState.HIDDEN)

    assert await bot.run(QUIET_END) == []
    assert await bot.run(EARLY - HOUR_BEFORE) == []
    assert await bot.statuses() == [DeliveryStatus.SKIPPED]


async def test_bot_that_was_down_sends_only_the_reminder_that_still_makes_sense(
    delivery_database: Database,
) -> None:
    bot = Bot(delivery_database, AFTERNOON - timedelta(days=3))
    user_id = await bot.user()
    await bot.marked_event(user_id, AFTERNOON)
    await bot.marked_event(user_id, AFTERNOON + timedelta(hours=5), 2)

    late_hour, late_day = await bot.run(AFTERNOON - timedelta(minutes=40))

    assert late_hour.startswith("⏰ Скоро начало: сегодня, 15:00")
    assert late_day.startswith("⏰ Напоминание: сегодня, 20:00")


async def test_concurrent_runs_and_a_restart_do_not_repeat_a_reminder(
    delivery_database: Database,
) -> None:
    bot = Bot(delivery_database, AFTERNOON - timedelta(days=3))
    user_id = await bot.user()
    event_id = await bot.marked_event(user_id, AFTERNOON)
    bot.clock.current = AFTERNOON - DAY_BEFORE

    queued = await asyncio.gather(*(bot.reminders.enqueue_due() for _ in range(4)))
    assert sum(queued) == 1
    # Telegram accepted the message, and the bot stopped before it closed the record.
    async with bot.sessions() as session:
        async with session.begin():
            await session.execute(
                update(NotificationOutbox).values(
                    status=DeliveryStatus.PROCESSING,
                    locked_at=bot.clock.current,
                    telegram_message_ids=[77],
                )
            )

    # Whatever has changed since, the message was sent.
    await bot.attendance.set(user_id, event_id, going=False)
    assert await bot.run(AFTERNOON - DAY_BEFORE + timedelta(minutes=6)) == []
    assert await bot.statuses() == [DeliveryStatus.SENT]


async def test_reminder_is_checked_again_before_a_retry(delivery_database: Database) -> None:
    bot = Bot(delivery_database, AFTERNOON - timedelta(days=3))
    user_id = await bot.user()
    first = await bot.marked_event(user_id, AFTERNOON, 1)
    await bot.marked_event(user_id, AFTERNOON, 2)
    later = timedelta(minutes=1)
    bot.gateway.outcomes = [
        TelegramSendError("network", transient=True),
        TelegramSendError("network", transient=True),
    ]
    await bot.run(AFTERNOON - HOUR_BEFORE)
    assert await bot.statuses() == [DeliveryStatus.RETRY_WAIT] * 2

    await bot.attendance.set(user_id, first, going=False)
    (retried,) = await bot.run(AFTERNOON - HOUR_BEFORE + later)

    assert "• Event 2" in retried
    assert await bot.statuses() == [DeliveryStatus.SKIPPED, DeliveryStatus.SENT]


async def test_reminder_that_could_not_be_sent_before_the_start_is_dropped(
    delivery_database: Database,
) -> None:
    bot = Bot(delivery_database, AFTERNOON - timedelta(days=3))
    await bot.marked_event(await bot.user(), AFTERNOON)
    bot.gateway.outcomes = [
        TelegramSendError("flood", transient=True, retry_after=timedelta(hours=1))
    ]
    await bot.run(AFTERNOON - HOUR_BEFORE)

    assert await bot.run(AFTERNOON) == []
    assert await bot.statuses() == [DeliveryStatus.SKIPPED]


async def test_deleting_the_profile_deletes_queued_reminders(delivery_database: Database) -> None:
    bot = Bot(delivery_database, EARLY - timedelta(days=3))
    user_id = await bot.user()
    await bot.marked_event(user_id, EARLY)
    await bot.run(EARLY - DAY_BEFORE)
    assert await bot.statuses() == [DeliveryStatus.PENDING]
    users = UserService(
        bot.sessions,
        access_mode=AccessMode.PUBLIC,
        allowed_telegram_ids=frozenset(),
        admin_telegram_ids=frozenset(),
    )

    await users.delete_profile(user_id)

    async with bot.sessions() as session:
        assert await session.scalar(select(func.count()).select_from(NotificationOutbox)) == 0
    assert await bot.run(QUIET_END) == []


async def test_reminder_uses_the_language_of_the_user(delivery_database: Database) -> None:
    bot = Bot(delivery_database, AFTERNOON - timedelta(days=3))
    event_id = await bot.marked_event(await bot.user(locale=Locale.KZ), AFTERNOON)
    async with bot.sessions() as session:
        async with session.begin():
            session.add(
                EventLocalization(
                    event_id=event_id, locale=Locale.KZ, title="Кездесу", content_hash="kz"
                )
            )

    (message,) = await bot.run(AFTERNOON - DAY_BEFORE)

    assert message.startswith("⏰ Еске салу: ертең, 15:00\n\n• Кездесу\n")


async def test_reminders_do_not_join_or_block_a_digest(delivery_database: Database) -> None:
    bot = Bot(delivery_database, EARLY - timedelta(days=3))
    user_id = await bot.user()
    event_id = await bot.marked_event(user_id, EARLY)
    bot.clock.current = EARLY - DAY_BEFORE
    await bot.reminders.enqueue_due()
    await add_change(
        bot.sessions, event_id, 2, NotificationType.IMPORTANT_CHANGE, change_data=ADDRESS
    )
    await outbox_service(bot.sessions, bot.clock).materialize()

    messages = await bot.run(QUIET_END)

    assert sorted(message[0] for message in messages) == ["⏰", "✏"]
