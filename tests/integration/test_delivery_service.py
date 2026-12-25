from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from datetime import UTC, datetime, time, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import delete, func, select, text, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from terricon_events_bot.application.attendance import AttendanceService
from terricon_events_bot.application.clock import Clock
from terricon_events_bot.application.notifications import (
    DeliveryWorker,
    DigestChunk,
    DigestEntry,
    DigestRenderer,
    EventButton,
    OutboxService,
    QuietHours,
    ReminderService,
    TelegramSendError,
)
from terricon_events_bot.application.notifications.assembly import DigestAssembler
from terricon_events_bot.application.operations import (
    AdminAlertService,
    OperationsService,
    RuntimeFailureAlertService,
)
from terricon_events_bot.application.subscriptions import (
    SubscriptionMode,
    SubscriptionService,
)
from terricon_events_bot.composition import Foundation
from terricon_events_bot.domain.enums import (
    BroadcastAudience,
    BroadcastStatus,
    CategorySlug,
    ClassificationStatus,
    DeliveryStatus,
    EventState,
    Locale,
    NotificationType,
    SourceTheme,
)
from terricon_events_bot.infrastructure.database import create_engine, create_session_factory
from terricon_events_bot.infrastructure.models import (
    Broadcast,
    BroadcastDelivery,
    DomainChange,
    Event,
    EventClassification,
    EventLocalization,
    NotificationDelivery,
    NotificationOutbox,
    User,
)
from terricon_events_bot.localization import LocalizationCatalog
from terricon_events_bot.runtime import RuntimeJobs

pytestmark = pytest.mark.postgres
PROJECT_ROOT = Path(__file__).resolve().parents[2]
ALMATY = ZoneInfo("Asia/Almaty")
QUIET_HOURS = QuietHours(ALMATY, time(22), time(9))
# How a digest shows the changes ADDRESS and FORMAT.
ADDRESS_LINE = "📍 Адрес: A → B"
FORMAT_LINE = "💻 Формат: Онлайн → Офлайн"


class FrozenClock:
    def __init__(self, current: datetime) -> None:
        self.current = current

    def now(self) -> datetime:
        return self.current

    def advance(self, delta: timedelta) -> None:
        self.current += delta


class FakeGateway:
    def __init__(self, outcomes: list[int | TelegramSendError] | None = None) -> None:
        self.outcomes = list(outcomes or [])
        self.calls: list[tuple[int, str]] = []
        self.buttons: list[tuple[EventButton, ...]] = []
        self._next_message_id = 1000

    async def send_message(
        self, telegram_id: int, message: str, buttons: Sequence[EventButton] = ()
    ) -> int:
        self.calls.append((telegram_id, message))
        self.buttons.append(tuple(buttons))
        if self.outcomes:
            outcome = self.outcomes.pop(0)
            if isinstance(outcome, TelegramSendError):
                raise outcome
            return outcome
        self._next_message_id += 1
        return self._next_message_id


class SlowGateway(FakeGateway):
    async def send_message(
        self, telegram_id: int, message: str, buttons: Sequence[EventButton] = ()
    ) -> int:
        await asyncio.sleep(0.05)
        return await super().send_message(telegram_id, message, buttons)


@pytest.fixture
async def delivery_database(
    migrated_database_url: str,
) -> AsyncIterator[tuple[AsyncEngine, async_sessionmaker[AsyncSession]]]:
    engine = create_engine(migrated_database_url)
    async with engine.begin() as connection:
        await connection.execute(text("TRUNCATE TABLE users, events RESTART IDENTITY CASCADE"))
    try:
        yield engine, create_session_factory(engine)
    finally:
        async with engine.begin() as connection:
            await connection.execute(text("TRUNCATE TABLE users, events RESTART IDENTITY CASCADE"))
        await engine.dispose()


def outbox_service(
    session_factory: async_sessionmaker[AsyncSession],
    clock: FrozenClock,
) -> OutboxService:
    return OutboxService(session_factory, QUIET_HOURS, clock=cast(Clock, clock))


def delivery_worker(
    session_factory: async_sessionmaker[AsyncSession],
    gateway: FakeGateway,
    clock: FrozenClock,
    *,
    text_limit: int = 4000,
) -> DeliveryWorker:
    renderer = DigestRenderer(
        LocalizationCatalog.load(PROJECT_ROOT / "locales"),
        timezone=ALMATY,
        text_limit=text_limit,
    )
    return DeliveryWorker(session_factory, gateway, renderer, QUIET_HOURS, clock=cast(Clock, clock))


async def add_user(
    session_factory: async_sessionmaker[AsyncSession],
    telegram_id: int,
    mode: SubscriptionMode,
    categories: tuple[CategorySlug, ...] = (),
) -> int:
    async with session_factory() as session:
        async with session.begin():
            user = User(
                telegram_id=telegram_id,
                locale=Locale.RU,
                onboarding_completed=True,
                access_granted=True,
            )
            session.add(user)
            await session.flush()
            user_id = user.id
    await SubscriptionService(session_factory).replace(user_id, mode, categories)
    return user_id


async def add_event(
    session_factory: async_sessionmaker[AsyncSession],
    source_id: int,
    title: str,
    starts_at: datetime,
    *,
    event_type: str | None = None,
) -> int:
    async with session_factory() as session:
        async with session.begin():
            event = Event(
                source_id=source_id,
                source_theme=SourceTheme.IT,
                starts_at=starts_at,
                event_type=event_type,
                revision=1,
            )
            session.add(event)
            await session.flush()
            session.add(
                EventLocalization(
                    event_id=event.id,
                    locale=Locale.RU,
                    title=title,
                    content_hash=f"hash-{source_id}",
                )
            )
            return event.id


async def add_change(
    session_factory: async_sessionmaker[AsyncSession],
    event_id: int,
    revision: int,
    notification_type: NotificationType,
    *,
    old_categories: tuple[CategorySlug, ...] = (),
    new_categories: tuple[CategorySlug, ...] = (),
    change_data: dict[str, object] | None = None,
    created_at: datetime | None = None,
) -> int:
    async with session_factory() as session:
        async with session.begin():
            change = DomainChange(
                event_id=event_id,
                event_revision=revision,
                notification_type=notification_type,
                old_categories=[item.value for item in old_categories],
                new_categories=[item.value for item in new_categories],
                change_data=change_data or {},
                created_at=created_at,
            )
            session.add(change)
            await session.flush()
            return change.id


@pytest.mark.asyncio
async def test_materialization_uses_category_union_and_is_idempotent(
    delivery_database: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    _, session_factory = delivery_database
    all_user = await add_user(session_factory, 4100001, SubscriptionMode.ALL)
    old_user = await add_user(
        session_factory,
        4100002,
        SubscriptionMode.CATEGORIES,
        (CategorySlug.AI_DATA, CategorySlug.MARKETING_SALES),
    )
    new_user = await add_user(
        session_factory,
        4100003,
        SubscriptionMode.CATEGORIES,
        (CategorySlug.MARKETING_SALES,),
    )
    await add_user(
        session_factory,
        4100004,
        SubscriptionMode.CATEGORIES,
        (CategorySlug.DESIGN_CREATIVE,),
    )
    event_id = await add_event(
        session_factory, 5100001, "Changed event", datetime(2030, 1, 5, tzinfo=UTC)
    )
    await add_change(
        session_factory,
        event_id,
        1,
        NotificationType.IMPORTANT_CHANGE,
        old_categories=(CategorySlug.AI_DATA,),
        new_categories=(CategorySlug.MARKETING_SALES,),
        change_data={"starts_at": {"old": "a", "new": "b"}},
    )
    clock = FrozenClock(datetime(2030, 1, 1, 7, tzinfo=UTC))
    service = outbox_service(session_factory, clock)

    concurrent = await asyncio.gather(service.materialize(), service.materialize())
    second = await service.materialize()

    async with session_factory() as session:
        deliveries = (
            await session.scalars(select(NotificationDelivery).order_by(NotificationDelivery.id))
        ).all()
        changes = (await session.scalars(select(DomainChange))).all()

    assert sum(item.changes for item in concurrent) == 1
    assert sum(item.deliveries for item in concurrent) == 3
    assert sum(item.outboxes for item in concurrent) == 3
    assert second.changes == second.deliveries == second.outboxes == 0
    assert {item.user_id for item in deliveries} == {all_user, old_user, new_user}
    assert len(deliveries) == 3
    assert changes[0].materialized_at == clock.now()


@pytest.mark.asyncio
async def test_materialization_waits_for_categories_from_pending_classification(
    delivery_database: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    _, session_factory = delivery_database
    old_user = await add_user(
        session_factory,
        4100101,
        SubscriptionMode.CATEGORIES,
        (CategorySlug.AI_DATA,),
    )
    new_user = await add_user(
        session_factory,
        4100102,
        SubscriptionMode.CATEGORIES,
        (CategorySlug.MARKETING_SALES,),
    )
    event_id = await add_event(
        session_factory,
        5100101,
        "Reclassified event",
        datetime(2030, 1, 5, tzinfo=UTC),
    )
    change_id = await add_change(
        session_factory,
        event_id,
        2,
        NotificationType.IMPORTANT_CHANGE,
        old_categories=(CategorySlug.AI_DATA,),
        new_categories=(CategorySlug.AI_DATA,),
        change_data={"titles": {"old": {"ru": "Old"}, "new": {"ru": "New"}}},
        created_at=datetime(2030, 1, 1, 7, tzinfo=UTC),
    )
    now = datetime(2030, 1, 1, 7, tzinfo=UTC)
    async with session_factory() as session:
        async with session.begin():
            session.add(
                EventClassification(
                    event_id=event_id,
                    status=ClassificationStatus.PENDING,
                    semantic_hash="pending-hash",
                    first_attempt_at=now,
                    next_attempt_at=now,
                    result_metadata={"queued_revision": 2},
                )
            )
    service = outbox_service(session_factory, FrozenClock(now))

    pending = await service.materialize()

    async with session_factory() as session:
        change = await session.get(DomainChange, change_id)
        assert change is not None and change.materialized_at is None
    async with session_factory() as session:
        async with session.begin():
            classification = await session.get(
                EventClassification,
                event_id,
                with_for_update=True,
            )
            assert classification is not None
            classification.status = ClassificationStatus.COMPLETED
            change = await session.get(DomainChange, change_id, with_for_update=True)
            assert change is not None
            change.new_categories = [CategorySlug.MARKETING_SALES.value]

    completed = await service.materialize()

    async with session_factory() as session:
        recipient_ids = set(await session.scalars(select(NotificationDelivery.user_id)))

    assert pending.changes == pending.deliveries == pending.outboxes == 0
    assert completed.changes == 1
    assert completed.deliveries == completed.outboxes == 2
    assert recipient_ids == {old_user, new_user}


async def add_unfinished_classification(
    session_factory: async_sessionmaker[AsyncSession],
    event_id: int,
    status: ClassificationStatus = ClassificationStatus.PENDING,
) -> None:
    async with session_factory() as session:
        async with session.begin():
            session.add(
                EventClassification(
                    event_id=event_id,
                    status=status,
                    semantic_hash="pending-hash",
                    result_metadata={},
                )
            )


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [ClassificationStatus.PENDING, ClassificationStatus.RETRY_WAIT])
@pytest.mark.parametrize(
    "notification_type",
    [NotificationType.IMPORTANT_CHANGE, NotificationType.CANCELLATION],
)
async def test_change_waits_for_classification_no_longer_than_30_minutes(
    delivery_database: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    status: ClassificationStatus,
    notification_type: NotificationType,
) -> None:
    _, session_factory = delivery_database
    user_id = await add_user(
        session_factory, 4100111, SubscriptionMode.CATEGORIES, (CategorySlug.AI_DATA,)
    )
    created_at = datetime(2030, 1, 1, 7, tzinfo=UTC)
    event_id = await add_event(
        session_factory, 5100111, "Stuck event", datetime(2030, 1, 5, tzinfo=UTC)
    )
    await add_change(
        session_factory,
        event_id,
        2,
        notification_type,
        old_categories=(CategorySlug.AI_DATA,),
        new_categories=(CategorySlug.AI_DATA,),
        created_at=created_at,
    )
    await add_unfinished_classification(session_factory, event_id, status)
    clock = FrozenClock(created_at + timedelta(minutes=30) - timedelta(seconds=1))
    service = outbox_service(session_factory, clock)

    early = await service.materialize()
    clock.advance(timedelta(seconds=1))
    released = await service.materialize()

    async with session_factory() as session:
        recipient_ids = list(await session.scalars(select(NotificationDelivery.user_id)))
    assert early.changes == 0
    assert released.changes == released.deliveries == released.outboxes == 1
    assert recipient_ids == [user_id]


@pytest.mark.asyncio
async def test_waiting_changes_do_not_take_the_batch_limit_from_ready_ones(
    delivery_database: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    _, session_factory = delivery_database
    await add_user(session_factory, 4100121, SubscriptionMode.ALL)
    now = datetime(2030, 1, 1, 7, tzinfo=UTC)
    change_ids = []
    for source_id, created_at in (
        (5100121, now),
        (5100122, now - timedelta(minutes=30)),
    ):
        event_id = await add_event(
            session_factory, source_id, "Queued event", datetime(2030, 1, 5, tzinfo=UTC)
        )
        change_ids.append(
            await add_change(
                session_factory,
                event_id,
                2,
                NotificationType.IMPORTANT_CHANGE,
                created_at=created_at,
            )
        )
        await add_unfinished_classification(session_factory, event_id)

    result = await outbox_service(session_factory, FrozenClock(now)).materialize(limit=1)

    async with session_factory() as session:
        materialized = list(
            await session.scalars(
                select(DomainChange.id).where(DomainChange.materialized_at.is_not(None))
            )
        )
    assert result.changes == 1
    assert materialized == change_ids[1:]


@pytest.mark.asyncio
async def test_program_changes_do_not_wait_for_classification(
    delivery_database: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    _, session_factory = delivery_database
    user_id = await add_user(session_factory, 4100131, SubscriptionMode.NONE)
    await SubscriptionService(session_factory).toggle_programs(user_id)
    now = datetime(2030, 1, 1, 7, tzinfo=UTC)
    event_id = await add_event(
        session_factory,
        5100131,
        "Accelerator",
        datetime(2030, 1, 5, tzinfo=UTC),
        event_type="accelerator",
    )
    await add_change(
        session_factory, event_id, 2, NotificationType.IMPORTANT_CHANGE, created_at=now
    )
    await add_unfinished_classification(session_factory, event_id)

    result = await outbox_service(session_factory, FrozenClock(now)).materialize()

    assert result.changes == result.deliveries == result.outboxes == 1


@pytest.mark.asyncio
async def test_program_announcement_does_not_wait_for_classification(
    delivery_database: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    _, session_factory = delivery_database
    user_id = await add_user(session_factory, 4100132, SubscriptionMode.NONE)
    await SubscriptionService(session_factory).toggle_programs(user_id)
    now = datetime(2030, 1, 1, 7, tzinfo=UTC)
    event_id = await add_event(
        session_factory,
        5100132,
        "Accelerator",
        datetime(2030, 1, 5, tzinfo=UTC),
        event_type="accelerator",
    )
    await add_change(session_factory, event_id, 1, NotificationType.NEW_EVENT, created_at=now)
    await add_unfinished_classification(session_factory, event_id)

    result = await outbox_service(session_factory, FrozenClock(now)).materialize()

    assert result.changes == result.deliveries == result.outboxes == 1


@pytest.mark.asyncio
async def test_new_event_keeps_waiting_for_classification_after_30_minutes(
    delivery_database: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    _, session_factory = delivery_database
    await add_user(session_factory, 4100141, SubscriptionMode.ALL)
    now = datetime(2030, 1, 1, 7, tzinfo=UTC)
    event_id = await add_event(
        session_factory, 5100141, "New event", datetime(2030, 1, 5, tzinfo=UTC)
    )
    await add_change(
        session_factory,
        event_id,
        1,
        NotificationType.NEW_EVENT,
        created_at=now - timedelta(days=1),
    )
    await add_unfinished_classification(session_factory, event_id)

    result = await outbox_service(session_factory, FrozenClock(now)).materialize()

    assert result.changes == 0


@pytest.mark.asyncio
async def test_timed_out_change_and_finishing_classification_notify_each_user_once(
    delivery_database: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    _, session_factory = delivery_database
    old_user = await add_user(
        session_factory, 4100151, SubscriptionMode.CATEGORIES, (CategorySlug.AI_DATA,)
    )
    new_user = await add_user(
        session_factory,
        4100152,
        SubscriptionMode.CATEGORIES,
        (CategorySlug.MARKETING_SALES,),
    )
    now = datetime(2030, 1, 1, 7, tzinfo=UTC)
    event_id = await add_event(
        session_factory, 5100151, "Racing event", datetime(2030, 1, 5, tzinfo=UTC)
    )
    change_id = await add_change(
        session_factory,
        event_id,
        2,
        NotificationType.IMPORTANT_CHANGE,
        old_categories=(CategorySlug.AI_DATA,),
        new_categories=(CategorySlug.AI_DATA,),
        created_at=now - timedelta(minutes=30),
    )
    await add_unfinished_classification(session_factory, event_id)
    service = outbox_service(session_factory, FrozenClock(now))

    # The classification result is being written: its transaction holds the change row.
    async with session_factory() as session:
        async with session.begin():
            classification = await session.get(EventClassification, event_id, with_for_update=True)
            assert classification is not None
            classification.status = ClassificationStatus.COMPLETED
            await session.execute(
                update(DomainChange)
                .where(DomainChange.id == change_id)
                .values(new_categories=[CategorySlug.MARKETING_SALES.value])
            )
            during = await asyncio.wait_for(service.materialize(), timeout=5)
    after = await service.materialize()
    repeated = await service.materialize()

    async with session_factory() as session:
        recipient_ids = list(await session.scalars(select(NotificationDelivery.user_id)))
    assert during.changes == 0
    assert after.changes == 1
    assert repeated.changes == repeated.deliveries == 0
    assert sorted(recipient_ids) == sorted([old_user, new_user])


@pytest.mark.asyncio
async def test_materialization_skips_changes_for_events_that_already_ended(
    delivery_database: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    _, session_factory = delivery_database
    user_id = await add_user(session_factory, 4100201, SubscriptionMode.ALL)
    # 2030-01-10 12:00 Almaty; "today" starts at 2030-01-09 19:00 UTC.
    clock = FrozenClock(datetime(2030, 1, 10, 7, tzinfo=UTC))
    ended = await add_event(
        session_factory, 5100201, "Yesterday event", datetime(2030, 1, 9, 12, tzinfo=UTC)
    )
    today = await add_event(
        session_factory, 5100202, "Evening event", datetime(2030, 1, 10, 13, tzinfo=UTC)
    )
    skipped_changes = [
        await add_change(
            session_factory,
            ended,
            revision,
            notification_type,
            new_categories=(CategorySlug.AI_DATA,),
            change_data={"registration_url": {"old": "https://a.example/", "new": None}},
        )
        for revision, notification_type in enumerate(
            (
                NotificationType.NEW_EVENT,
                NotificationType.IMPORTANT_CHANGE,
                NotificationType.CANCELLATION,
            ),
            start=1,
        )
    ]
    await add_change(
        session_factory,
        today,
        2,
        NotificationType.IMPORTANT_CHANGE,
        new_categories=(CategorySlug.AI_DATA,),
        change_data={"address": {"old": "A", "new": "B"}},
    )

    result = await outbox_service(session_factory, clock).materialize()

    async with session_factory() as session:
        deliveries = (await session.scalars(select(NotificationDelivery))).all()
        skipped = (
            await session.scalars(select(DomainChange).where(DomainChange.id.in_(skipped_changes)))
        ).all()

    assert result.changes == 4
    assert [(item.user_id, item.event_id) for item in deliveries] == [(user_id, today)]
    assert all(change.materialized_at == clock.now() for change in skipped)


@pytest.mark.asyncio
async def test_materialization_skips_updates_for_events_that_already_started(
    delivery_database: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    _, session_factory = delivery_database
    user_id = await add_user(session_factory, 4100202, SubscriptionMode.ALL)
    # 2030-01-10 22:30 Almaty: the 19:00 event is over, but its day is not.
    clock = FrozenClock(datetime(2030, 1, 10, 17, 30, tzinfo=UTC))
    started = await add_event(
        session_factory, 5100203, "Evening stream", datetime(2030, 1, 10, 14, tzinfo=UTC)
    )
    late = await add_event(
        session_factory, 5100204, "Late event", datetime(2030, 1, 10, 18, tzinfo=UTC)
    )
    skipped_changes = [
        await add_change(
            session_factory,
            started,
            revision,
            notification_type,
            new_categories=(CategorySlug.AI_DATA,),
            change_data={"registration_url": {"old": "https://a.example/", "new": None}},
        )
        for revision, notification_type in (
            (2, NotificationType.IMPORTANT_CHANGE),
            (3, NotificationType.CANCELLATION),
        )
    ]
    await add_change(
        session_factory,
        started,
        1,
        NotificationType.NEW_EVENT,
        new_categories=(CategorySlug.AI_DATA,),
    )
    await add_change(
        session_factory,
        late,
        2,
        NotificationType.IMPORTANT_CHANGE,
        new_categories=(CategorySlug.AI_DATA,),
        change_data={"address": {"old": "A", "new": "B"}},
    )

    result = await outbox_service(session_factory, clock).materialize()

    async with session_factory() as session:
        deliveries = (await session.scalars(select(NotificationDelivery))).all()
        skipped = (
            await session.scalars(select(DomainChange).where(DomainChange.id.in_(skipped_changes)))
        ).all()

    assert result.changes == 4
    assert sorted((item.user_id, item.event_id, item.notification_type) for item in deliveries) == [
        (user_id, started, NotificationType.NEW_EVENT),
        (user_id, late, NotificationType.IMPORTANT_CHANGE),
    ]
    assert all(change.materialized_at == clock.now() for change in skipped)


@pytest.mark.asyncio
async def test_change_without_recipients_is_not_replayed_to_future_subscriber(
    delivery_database: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    _, session_factory = delivery_database
    event_id = await add_event(
        session_factory, 5100002, "Old event", datetime(2030, 1, 5, tzinfo=UTC)
    )
    await add_change(
        session_factory,
        event_id,
        1,
        NotificationType.NEW_EVENT,
        new_categories=(CategorySlug.OTHER,),
    )
    service = outbox_service(session_factory, FrozenClock(datetime(2030, 1, 1, 7, tzinfo=UTC)))

    result = await service.materialize()
    await add_user(session_factory, 4100005, SubscriptionMode.ALL)
    repeated = await service.materialize()

    async with session_factory() as session:
        count = await session.scalar(select(func.count()).select_from(NotificationDelivery))

    assert result == result.__class__(changes=1, deliveries=0, outboxes=0)
    assert repeated.changes == 0
    assert count == 0


@pytest.mark.asyncio
async def test_quiet_hours_merge_changes_and_deduplicate_event_in_one_batch(
    delivery_database: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    _, session_factory = delivery_database
    user_id = await add_user(session_factory, 4100006, SubscriptionMode.ALL)
    event_id = await add_event(
        session_factory, 5100003, "Night event", datetime(2030, 1, 5, tzinfo=UTC)
    )
    clock = FrozenClock(datetime(2030, 1, 1, 18, tzinfo=UTC))  # 23:00 Almaty
    service = outbox_service(session_factory, clock)
    await add_change(
        session_factory,
        event_id,
        1,
        NotificationType.NEW_EVENT,
        new_categories=(CategorySlug.OTHER,),
    )
    await service.materialize()
    await add_change(
        session_factory,
        event_id,
        2,
        NotificationType.IMPORTANT_CHANGE,
        old_categories=(CategorySlug.OTHER,),
        new_categories=(CategorySlug.OTHER,),
        change_data={"titles": {"old": {"ru": "A"}, "new": {"ru": "B"}}},
    )

    second = await service.materialize()

    async with session_factory() as session:
        outboxes = (
            await session.scalars(
                select(NotificationOutbox).where(NotificationOutbox.user_id == user_id)
            )
        ).all()
        deliveries = (
            await session.scalars(
                select(NotificationDelivery).where(NotificationDelivery.user_id == user_id)
            )
        ).all()

    assert second.outboxes == 0
    assert len(outboxes) == 1
    assert outboxes[0].available_at == datetime(2030, 1, 2, 4, tzinfo=UTC)
    assert [item.outbox_id for item in deliveries] == [outboxes[0].id] * 2
    assert outboxes[0].payload == {"version": 1, "assembled": False}

    clock.current = outboxes[0].available_at
    gateway = FakeGateway()
    await delivery_worker(session_factory, gateway, clock).run_batch()

    ((_, message),) = gateway.calls
    assert message.count("Night event") == 1
    assert await delivery_statuses(session_factory) == [DeliveryStatus.SENT] * 2


async def add_new_event_change(
    session_factory: async_sessionmaker[AsyncSession], source_id: int, title: str
) -> None:
    event_id = await add_event(session_factory, source_id, title, datetime(2030, 1, 5, tzinfo=UTC))
    await add_change(
        session_factory,
        event_id,
        1,
        NotificationType.NEW_EVENT,
        new_categories=(CategorySlug.OTHER,),
    )


async def user_outboxes(
    session_factory: async_sessionmaker[AsyncSession], user_id: int
) -> list[NotificationOutbox]:
    async with session_factory() as session:
        return list(
            (
                await session.scalars(
                    select(NotificationOutbox)
                    .where(NotificationOutbox.user_id == user_id)
                    .order_by(NotificationOutbox.id)
                )
            ).all()
        )


async def set_outbox_status(
    session_factory: async_sessionmaker[AsyncSession], user_id: int, status: DeliveryStatus
) -> None:
    async with session_factory() as session:
        async with session.begin():
            await session.execute(
                update(NotificationOutbox)
                .where(NotificationOutbox.user_id == user_id)
                .values(status=status)
            )


@pytest.mark.parametrize(
    "status", [DeliveryStatus.BLOCKED, DeliveryStatus.FAILED, DeliveryStatus.SENT]
)
@pytest.mark.asyncio
async def test_finished_night_batch_does_not_block_new_ones(
    delivery_database: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    status: DeliveryStatus,
) -> None:
    _, session_factory = delivery_database
    first = await add_user(session_factory, 4100020, SubscriptionMode.ALL)
    second = await add_user(session_factory, 4100021, SubscriptionMode.ALL)
    clock = FrozenClock(datetime(2030, 1, 1, 18, tzinfo=UTC))
    service = outbox_service(session_factory, clock)
    await add_new_event_change(session_factory, 5100401, "Before")
    await service.materialize()
    await set_outbox_status(session_factory, first, status)
    await add_new_event_change(session_factory, 5100402, "After")

    result = await service.materialize()

    old, new = await user_outboxes(session_factory, first)
    (_,) = await user_outboxes(session_factory, second)
    assert result.outboxes == 1
    assert old.status is status
    assert new.status is DeliveryStatus.PENDING
    assert new.batch_key == old.batch_key

    clock.current = new.available_at
    gateway = FakeGateway()
    await delivery_worker(session_factory, gateway, clock).run_batch()

    messages = dict(gateway.calls)
    assert len(gateway.calls) == 2
    assert "After" in messages[4100020] and "Before" not in messages[4100020]
    assert "After" in messages[4100021] and "Before" in messages[4100021]


@pytest.mark.parametrize("status", [DeliveryStatus.RETRY_WAIT, DeliveryStatus.PROCESSING])
@pytest.mark.asyncio
async def test_night_batch_already_in_sending_gets_no_new_deliveries(
    delivery_database: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    status: DeliveryStatus,
) -> None:
    _, session_factory = delivery_database
    user_id = await add_user(session_factory, 4100022, SubscriptionMode.ALL)
    clock = FrozenClock(datetime(2030, 1, 1, 18, tzinfo=UTC))
    service = outbox_service(session_factory, clock)
    await add_new_event_change(session_factory, 5100411, "First")
    await service.materialize()
    await set_outbox_status(session_factory, user_id, status)
    (before,) = await user_outboxes(session_factory, user_id)
    await add_new_event_change(session_factory, 5100412, "Second")
    second = await service.materialize()
    await add_new_event_change(session_factory, 5100413, "Third")

    third = await service.materialize()

    old, new = await user_outboxes(session_factory, user_id)
    assert (second.outboxes, third.outboxes) == (1, 0)
    assert old.payload == before.payload
    assert new.status is DeliveryStatus.PENDING
    assert new.available_at == old.available_at

    clock.current = new.available_at
    gateway = FakeGateway()
    await delivery_worker(session_factory, gateway, clock).run_batch()

    first_message, second_message = sorted(
        (message for _, message in gateway.calls), key=lambda message: "First" not in message
    )
    assert "First" in first_message
    assert "Second" not in first_message and "Third" not in first_message
    assert "Second" in second_message and "Third" in second_message


@pytest.mark.parametrize(
    "status", [DeliveryStatus.PENDING, DeliveryStatus.RETRY_WAIT, DeliveryStatus.PROCESSING]
)
@pytest.mark.asyncio
async def test_worker_claims_nothing_during_quiet_hours(
    delivery_database: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    status: DeliveryStatus,
) -> None:
    _, session_factory = delivery_database
    user_id = await add_user(session_factory, 4100023, SubscriptionMode.ALL)
    clock = FrozenClock(datetime(2030, 1, 1, 16, 59, tzinfo=UTC))  # 21:59 Almaty
    await add_new_event_change(session_factory, 5100421, "Evening")
    await outbox_service(session_factory, clock).materialize()
    await set_outbox_status(session_factory, user_id, status)
    gateway = FakeGateway()
    worker = delivery_worker(session_factory, gateway, clock)

    for night in (
        datetime(2030, 1, 1, 17, tzinfo=UTC),  # 22:00 Almaty
        datetime(2030, 1, 2, 3, 59, 59, tzinfo=UTC),  # 08:59:59 Almaty
    ):
        clock.current = night
        assert (await worker.run_batch()).claimed == 0
    (waiting,) = await user_outboxes(session_factory, user_id)
    assert waiting.status is status
    assert waiting.attempts == 0
    assert gateway.calls == []

    clock.current = datetime(2030, 1, 2, 4, tzinfo=UTC)  # 09:00 Almaty
    assert (await worker.run_batch()).sent == 1


class AdvancingGateway(FakeGateway):
    def __init__(self, clock: FrozenClock) -> None:
        super().__init__()
        self.clock = clock

    async def send_message(
        self, telegram_id: int, message: str, buttons: Sequence[EventButton] = ()
    ) -> int:
        self.clock.advance(timedelta(minutes=2))
        return await super().send_message(telegram_id, message, buttons)


@pytest.mark.asyncio
async def test_batch_started_before_quiet_hours_is_sent_to_the_end(
    delivery_database: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    _, session_factory = delivery_database
    await add_user(session_factory, 4100024, SubscriptionMode.ALL)
    clock = FrozenClock(datetime(2030, 1, 1, 16, 59, tzinfo=UTC))  # 21:59 Almaty
    for offset, letter in enumerate(("A", "B")):
        await add_new_event_change(session_factory, 5100431 + offset, letter * 60)
    await outbox_service(session_factory, clock).materialize()
    gateway = AdvancingGateway(clock)

    result = await delivery_worker(session_factory, gateway, clock, text_limit=130).run_batch()

    assert result.sent == 1
    assert len(gateway.calls) == 2


@pytest.mark.asyncio
async def test_worker_resumes_after_transient_failure_without_resending_acked_chunk(
    delivery_database: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    _, session_factory = delivery_database
    await add_user(session_factory, 4100007, SubscriptionMode.ALL)
    clock = FrozenClock(datetime(2030, 1, 1, 7, tzinfo=UTC))
    event_ids = []
    for offset, letter in enumerate(("A", "B"), start=1):
        event_id = await add_event(
            session_factory,
            5100010 + offset,
            letter * 60,
            datetime(2030, 1, 5 + offset, tzinfo=UTC),
        )
        event_ids.append(event_id)
        await add_change(
            session_factory,
            event_id,
            1,
            NotificationType.NEW_EVENT,
            new_categories=(CategorySlug.OTHER,),
        )
    await outbox_service(session_factory, clock).materialize()
    gateway = FakeGateway([101, TelegramSendError("network", transient=True), 102])
    worker = delivery_worker(session_factory, gateway, clock, text_limit=90)

    first = await worker.run_batch()
    clock.advance(timedelta(minutes=1))
    second = await worker.run_batch()

    async with session_factory() as session:
        outbox = await session.scalar(select(NotificationOutbox))
        statuses = (
            await session.scalars(
                select(NotificationDelivery.status).order_by(NotificationDelivery.id)
            )
        ).all()

    assert first.retrying == 1
    assert second.sent == 1
    assert len(gateway.calls) == 3
    assert gateway.calls[0][1] != gateway.calls[1][1]
    assert gateway.calls[1][1] == gateway.calls[2][1]
    # Every new event gets its own "open in bot" button, kept across retries.
    assert gateway.buttons == [
        (EventButton(event_ids[0], "📋 Открыть в боте"),),
        (EventButton(event_ids[1], "📋 Открыть в боте"),),
        (EventButton(event_ids[1], "📋 Открыть в боте"),),
    ]
    assert outbox is not None
    assert outbox.status is DeliveryStatus.SENT
    assert outbox.telegram_message_ids == [101, 102]
    assert statuses == [DeliveryStatus.SENT, DeliveryStatus.SENT]


@pytest.mark.asyncio
async def test_forbidden_deactivates_user_and_closes_all_pending_delivery(
    delivery_database: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    _, session_factory = delivery_database
    user_id = await add_user(session_factory, 4100008, SubscriptionMode.ALL)
    clock = FrozenClock(datetime(2030, 1, 1, 7, tzinfo=UTC))
    service = outbox_service(session_factory, clock)
    for offset in range(2):
        event_id = await add_event(
            session_factory,
            5100020 + offset,
            f"Blocked {offset}",
            datetime(2030, 1, 5 + offset, tzinfo=UTC),
        )
        await add_change(
            session_factory,
            event_id,
            1,
            NotificationType.NEW_EVENT,
            new_categories=(CategorySlug.OTHER,),
        )
        await service.materialize()
        if offset == 0:
            # A batch waiting for its retry takes no new deliveries, so there are two of them.
            await set_outbox_status(session_factory, user_id, DeliveryStatus.RETRY_WAIT)
    async with session_factory() as session:
        async with session.begin():
            broadcast = Broadcast(
                created_by_telegram_id=9990001,
                audience=BroadcastAudience.RU,
                status=BroadcastStatus.READY,
                total_count=1,
            )
            session.add(broadcast)
            await session.flush()
            session.add(
                BroadcastDelivery(
                    broadcast_id=broadcast.id,
                    user_id=user_id,
                    status=DeliveryStatus.PENDING,
                    next_attempt_at=clock.now(),
                )
            )
            broadcast_id = broadcast.id
    worker = delivery_worker(
        session_factory, FakeGateway([TelegramSendError("forbidden", blocked=True)]), clock
    )

    result = await worker.run_batch(limit=1)

    async with session_factory() as session:
        user = await session.get(User, user_id)
        outbox_statuses = (await session.scalars(select(NotificationOutbox.status))).all()
        delivery_statuses = (await session.scalars(select(NotificationDelivery.status))).all()
        broadcast = await session.get(Broadcast, broadcast_id)
        broadcast_delivery_status = await session.scalar(
            select(BroadcastDelivery.status).where(BroadcastDelivery.broadcast_id == broadcast_id)
        )

    assert result.blocked == 1
    assert user is not None and not user.is_active
    assert outbox_statuses == [DeliveryStatus.BLOCKED, DeliveryStatus.BLOCKED]
    assert delivery_statuses == [DeliveryStatus.BLOCKED, DeliveryStatus.BLOCKED]
    assert broadcast is not None
    assert broadcast.status is BroadcastStatus.COMPLETED
    assert broadcast.failed_count == 1
    assert broadcast_delivery_status is DeliveryStatus.BLOCKED


@pytest.mark.asyncio
async def test_permanent_error_is_failed_once_and_never_retried(
    delivery_database: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    _, session_factory = delivery_database
    await add_user(session_factory, 4100009, SubscriptionMode.ALL)
    clock = FrozenClock(datetime(2030, 1, 1, 7, tzinfo=UTC))
    event_id = await add_event(
        session_factory, 5100029, "Permanent", datetime(2030, 1, 5, tzinfo=UTC)
    )
    await add_change(
        session_factory,
        event_id,
        1,
        NotificationType.NEW_EVENT,
        new_categories=(CategorySlug.OTHER,),
    )
    await outbox_service(session_factory, clock).materialize()
    gateway = FakeGateway([TelegramSendError("bad_request")])
    worker = delivery_worker(session_factory, gateway, clock)

    first = await worker.run_batch()
    clock.advance(timedelta(days=1))
    second = await worker.run_batch()

    async with session_factory() as session:
        outbox_status = await session.scalar(select(NotificationOutbox.status))
        delivery_status = await session.scalar(select(NotificationDelivery.status))

    assert first.failed == 1
    assert second.claimed == 0
    assert len(gateway.calls) == 1
    assert outbox_status is DeliveryStatus.FAILED
    assert delivery_status is DeliveryStatus.FAILED


@pytest.mark.asyncio
async def test_incomplete_payload_fails_all_unrepresented_deliveries(
    delivery_database: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    _, session_factory = delivery_database
    await add_user(session_factory, 4100013, SubscriptionMode.ALL)
    clock = FrozenClock(datetime(2030, 1, 1, 7, tzinfo=UTC))
    for offset in range(2):
        event_id = await add_event(
            session_factory,
            5100041 + offset,
            f"Incomplete {offset}",
            datetime(2030, 1, 5 + offset, tzinfo=UTC),
        )
        await add_change(
            session_factory,
            event_id,
            1,
            NotificationType.NEW_EVENT,
            new_categories=(CategorySlug.OTHER,),
        )
    await outbox_service(session_factory, clock).materialize()
    async with session_factory() as session:
        async with session.begin():
            outbox = await session.scalar(select(NotificationOutbox).with_for_update())
            delivery_ids = tuple(
                (
                    await session.scalars(
                        select(NotificationDelivery.id).order_by(NotificationDelivery.id)
                    )
                ).all()
            )
            assert outbox is not None
            outbox.payload = {
                "version": 1,
                "chunks": [{"text": "partial", "delivery_ids": [delivery_ids[0]]}],
            }

    result = await delivery_worker(session_factory, FakeGateway(), clock).run_batch()

    async with session_factory() as session:
        outbox = await session.scalar(select(NotificationOutbox))
        deliveries = (
            await session.execute(
                select(NotificationDelivery.status, NotificationDelivery.last_error_code).order_by(
                    NotificationDelivery.id
                )
            )
        ).all()

    assert result.failed == 1
    assert outbox is not None
    assert outbox.status is DeliveryStatus.FAILED
    assert outbox.locked_at is None
    assert deliveries == [
        (DeliveryStatus.SENT, None),
        (DeliveryStatus.FAILED, "incomplete_payload"),
    ]


@pytest.mark.asyncio
async def test_concurrent_workers_claim_each_outbox_once(
    delivery_database: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    _, session_factory = delivery_database
    clock = FrozenClock(datetime(2030, 1, 1, 7, tzinfo=UTC))
    service = outbox_service(session_factory, clock)
    for offset in range(2):
        await add_user(session_factory, 4100010 + offset, SubscriptionMode.ALL)
    for offset in range(2):
        event_id = await add_event(
            session_factory,
            5100030 + offset,
            f"Concurrent {offset}",
            datetime(2030, 1, 5 + offset, tzinfo=UTC),
        )
        await add_change(
            session_factory,
            event_id,
            1,
            NotificationType.NEW_EVENT,
            new_categories=(CategorySlug.OTHER,),
        )
    await service.materialize()
    gateway = SlowGateway()
    workers = (
        delivery_worker(session_factory, gateway, clock),
        delivery_worker(session_factory, gateway, clock),
    )

    results = await asyncio.gather(*(worker.run_batch(limit=1) for worker in workers))

    async with session_factory() as session:
        statuses = (await session.scalars(select(NotificationOutbox.status))).all()

    assert sum(result.claimed for result in results) == 2
    assert len(gateway.calls) == 2
    assert len({telegram_id for telegram_id, _ in gateway.calls}) == 2
    assert statuses == [DeliveryStatus.SENT, DeliveryStatus.SENT]


@pytest.mark.parametrize("locked_at", [None, datetime(2030, 1, 1, 6, 50, tzinfo=UTC)])
@pytest.mark.asyncio
async def test_stale_processing_lease_is_recovered_after_restart(
    delivery_database: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    locked_at: datetime | None,
) -> None:
    _, session_factory = delivery_database
    await add_user(session_factory, 4100012, SubscriptionMode.ALL)
    clock = FrozenClock(datetime(2030, 1, 1, 7, tzinfo=UTC))
    event_id = await add_event(
        session_factory, 5100040, "Restart", datetime(2030, 1, 5, tzinfo=UTC)
    )
    await add_change(
        session_factory,
        event_id,
        1,
        NotificationType.NEW_EVENT,
        new_categories=(CategorySlug.OTHER,),
    )
    await outbox_service(session_factory, clock).materialize()
    async with session_factory() as session:
        async with session.begin():
            await session.execute(
                update(NotificationOutbox).values(
                    status=DeliveryStatus.PROCESSING,
                    locked_at=locked_at,
                )
            )
            await session.execute(
                update(NotificationDelivery).values(status=DeliveryStatus.PROCESSING)
            )

    result = await delivery_worker(session_factory, FakeGateway(), clock).run_batch()

    assert result.sent == 1


@pytest.mark.asyncio
async def test_digest_contains_safe_registration_link(
    delivery_database: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    _, session_factory = delivery_database
    await add_user(session_factory, 4100301, SubscriptionMode.ALL)
    linked = await add_event(session_factory, 5100301, "Linked", datetime(2030, 1, 5, tzinfo=UTC))
    unsafe = await add_event(session_factory, 5100302, "Unsafe", datetime(2030, 1, 6, tzinfo=UTC))
    async with session_factory() as session:
        async with session.begin():
            await session.execute(
                update(Event)
                .where(Event.id == linked)
                .values(registration_url="https://share.kz/gBZ5")
            )
            await session.execute(
                update(Event)
                .where(Event.id == unsafe)
                .values(registration_url="javascript:alert(1)")
            )
    for event_id in (linked, unsafe):
        await add_change(session_factory, event_id, 1, NotificationType.NEW_EVENT)

    clock = FrozenClock(datetime(2030, 1, 1, 7, tzinfo=UTC))
    gateway = FakeGateway()
    await outbox_service(session_factory, clock).materialize()
    await delivery_worker(session_factory, gateway, clock).run_batch()

    ((_, text_value),) = gateway.calls
    assert "https://share.kz/gBZ5" in text_value
    assert "javascript" not in text_value


@pytest.mark.asyncio
async def test_digest_registration_link_opens_the_site_form_when_anchored(
    delivery_database: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    _, session_factory = delivery_database
    await add_user(session_factory, 4100311, SubscriptionMode.ALL)
    event_id = await add_event(
        session_factory, 5100311, "Anchored", datetime(2030, 1, 5, tzinfo=UTC)
    )
    async with session_factory() as session:
        async with session.begin():
            await session.execute(
                update(Event)
                .where(Event.id == event_id)
                .values(registration_url="https://share.kz/gBZ5")
            )
            await session.execute(
                update(EventLocalization)
                .where(EventLocalization.event_id == event_id)
                .values(details_url="https://terricon.kz/ru/it#aleksanova28.10")
            )
    await add_change(session_factory, event_id, 1, NotificationType.NEW_EVENT)

    clock = FrozenClock(datetime(2030, 1, 1, 7, tzinfo=UTC))
    gateway = FakeGateway()
    await outbox_service(session_factory, clock).materialize()
    await delivery_worker(session_factory, gateway, clock).run_batch()

    ((_, text_value),) = gateway.calls
    assert "🔗 https://terricon.kz/ru/it#aleksanova28.10" in text_value
    assert "share.kz" not in text_value


@pytest.mark.asyncio
async def test_programs_reach_only_program_subscribers_with_a_kind_badge(
    delivery_database: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    _, session_factory = delivery_database
    await add_user(session_factory, 4200001, SubscriptionMode.ALL)
    category_user = await add_user(
        session_factory, 4200002, SubscriptionMode.CATEGORIES, (CategorySlug.AI_DATA,)
    )
    program_user = await add_user(session_factory, 4200003, SubscriptionMode.NONE)
    await SubscriptionService(session_factory).toggle_programs(program_user)
    both_user = await add_user(session_factory, 4200004, SubscriptionMode.ALL)
    await SubscriptionService(session_factory).toggle_programs(both_user)
    program_id = await add_event(
        session_factory,
        5200001,
        "Accelerator",
        datetime(2030, 1, 5, tzinfo=UTC),
        event_type="accelerator",
    )
    neconf_id = await add_event(
        session_factory,
        5200002,
        "Neconf",
        datetime(2030, 1, 5, tzinfo=UTC),
        event_type="neconf",
    )
    for event_id in (program_id, neconf_id):
        await add_change(
            session_factory,
            event_id,
            1,
            NotificationType.NEW_EVENT,
            new_categories=(CategorySlug.AI_DATA,),
            change_data={"new": True},
        )
    clock = FrozenClock(datetime(2030, 1, 1, 7, tzinfo=UTC))
    gateway = FakeGateway()

    await outbox_service(session_factory, clock).materialize()
    await delivery_worker(session_factory, gateway, clock).run_batch()

    async with session_factory() as session:
        recipients = {
            (row.event_id, row.user_id)
            for row in (await session.scalars(select(NotificationDelivery))).all()
        }

    assert {user for event, user in recipients if event == program_id} == {
        program_user,
        both_user,
    }
    assert category_user in {user for event, user in recipients if event == neconf_id}
    assert program_user not in {user for event, user in recipients if event == neconf_id}
    assert "🚀 Акселератор: Accelerator" in dict(gateway.calls)[4200003]


NIGHT = datetime(2030, 1, 1, 18, tzinfo=UTC)  # 23:00 Almaty
MORNING = datetime(2030, 1, 2, 4, tzinfo=UTC)  # 09:00 Almaty
GONE: dict[str, object] = {
    "is_available": {"old": True, "new": False},
    "state": {"old": "active", "new": "hidden"},
}
BACK: dict[str, object] = {
    "is_available": {"old": False, "new": True},
    "state": {"old": "hidden", "new": "active"},
}


async def update_event(
    session_factory: async_sessionmaker[AsyncSession], event_id: int, **values: object
) -> None:
    async with session_factory() as session:
        async with session.begin():
            await session.execute(update(Event).where(Event.id == event_id).values(**values))


async def rename_event(
    session_factory: async_sessionmaker[AsyncSession], event_id: int, title: str
) -> None:
    async with session_factory() as session:
        async with session.begin():
            await session.execute(
                update(EventLocalization)
                .where(EventLocalization.event_id == event_id)
                .values(title=title)
            )


async def delivery_statuses(
    session_factory: async_sessionmaker[AsyncSession],
) -> list[DeliveryStatus]:
    async with session_factory() as session:
        return list(
            (
                await session.scalars(
                    select(NotificationDelivery.status).order_by(NotificationDelivery.id)
                )
            ).all()
        )


async def queue_night_changes(
    session_factory: async_sessionmaker[AsyncSession],
    clock: FrozenClock,
    event_id: int,
    *changes: tuple[NotificationType, dict[str, object]],
    first_revision: int = 2,
) -> None:
    """Materialize every change separately, the way they join one night batch."""
    service = outbox_service(session_factory, clock)
    for revision, (notification_type, change_data) in enumerate(changes, start=first_revision):
        await add_change(
            session_factory, event_id, revision, notification_type, change_data=change_data
        )
        await service.materialize()


@pytest.mark.asyncio
async def test_digest_names_every_field_changed_overnight(
    delivery_database: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    _, session_factory = delivery_database
    await add_user(session_factory, 4300001, SubscriptionMode.ALL)
    event_id = await add_event(session_factory, 5300001, "Moved", datetime(2030, 1, 5, tzinfo=UTC))
    clock = FrozenClock(NIGHT)
    await queue_night_changes(
        session_factory,
        clock,
        event_id,
        (NotificationType.IMPORTANT_CHANGE, {"address": {"old": "A", "new": "B"}}),
        (NotificationType.IMPORTANT_CHANGE, {"format": {"old": "online", "new": "offline"}}),
        (NotificationType.IMPORTANT_CHANGE, {"titles": {"old": {"ru": "A"}, "new": {"ru": "B"}}}),
        (NotificationType.IMPORTANT_CHANGE, {"titles": {"old": {"ru": "B"}, "new": {"ru": "A"}}}),
    )
    clock.current = MORNING
    gateway = FakeGateway()

    result = await delivery_worker(session_factory, gateway, clock).run_batch()

    ((_, message),) = gateway.calls
    assert message.endswith(f"{FORMAT_LINE}\n{ADDRESS_LINE}")
    assert result.sent == 1
    assert await delivery_statuses(session_factory) == [DeliveryStatus.SENT] * 4


@pytest.mark.asyncio
async def test_event_that_disappeared_and_returned_overnight_is_not_mentioned(
    delivery_database: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    _, session_factory = delivery_database
    user_id = await add_user(session_factory, 4300011, SubscriptionMode.ALL)
    event_id = await add_event(session_factory, 5300011, "Back", datetime(2030, 1, 5, tzinfo=UTC))
    clock = FrozenClock(NIGHT)
    await queue_night_changes(
        session_factory,
        clock,
        event_id,
        (NotificationType.CANCELLATION, GONE),
        (NotificationType.IMPORTANT_CHANGE, BACK),
    )
    clock.current = MORNING
    gateway = FakeGateway()
    worker = delivery_worker(session_factory, gateway, clock)

    result = await worker.run_batch()
    clock.advance(timedelta(hours=1))
    repeated = await worker.run_batch()

    assert gateway.calls == []
    assert (result.claimed, result.sent, result.failed, result.skipped) == (1, 0, 0, 1)
    assert repeated.claimed == 0
    (outbox,) = await user_outboxes(session_factory, user_id)
    assert outbox.status is DeliveryStatus.SKIPPED
    assert outbox.locked_at is None and outbox.sent_at is None and outbox.last_error_code is None
    assert await delivery_statuses(session_factory) == [DeliveryStatus.SKIPPED] * 2


@pytest.mark.asyncio
async def test_event_returned_with_a_new_address_is_a_change_of_the_address_only(
    delivery_database: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    _, session_factory = delivery_database
    await add_user(session_factory, 4300021, SubscriptionMode.ALL)
    event_id = await add_event(session_factory, 5300021, "Back", datetime(2030, 1, 5, tzinfo=UTC))
    clock = FrozenClock(NIGHT)
    await queue_night_changes(
        session_factory,
        clock,
        event_id,
        (NotificationType.CANCELLATION, GONE),
        (NotificationType.IMPORTANT_CHANGE, {**BACK, "address": {"old": "A", "new": "B"}}),
    )
    clock.current = MORNING
    gateway = FakeGateway()

    await delivery_worker(session_factory, gateway, clock).run_batch()

    ((_, message),) = gateway.calls
    assert "Событие отменено" not in message
    assert message.endswith(ADDRESS_LINE)


@pytest.mark.asyncio
async def test_digest_uses_event_state_at_the_first_attempt(
    delivery_database: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    _, session_factory = delivery_database
    await add_user(session_factory, 4300031, SubscriptionMode.ALL)
    clock = FrozenClock(NIGHT)
    later = datetime(2030, 1, 5, tzinfo=UTC)
    started = datetime(2030, 1, 2, 3, tzinfo=UTC)  # 08:00 Almaty, an hour before the digest
    change = NotificationType.IMPORTANT_CHANGE
    address: dict[str, object] = {"address": {"old": "A", "new": "B"}}
    cases: tuple[tuple[str, NotificationType, dict[str, object], datetime, bool], ...] = (
        ("New available", NotificationType.NEW_EVENT, {"new": True}, later, True),
        ("New hidden", NotificationType.NEW_EVENT, {"new": True}, later, False),
        ("New started", NotificationType.NEW_EVENT, {"new": True}, started, True),
        ("Changed", change, address, later, True),
        ("Changed hidden", change, address, later, False),
        ("Changed started", change, address, started, True),
        ("Cancelled", NotificationType.CANCELLATION, GONE, later, False),
        ("Cancelled returned", NotificationType.CANCELLATION, GONE, later, True),
        ("Cancelled started", NotificationType.CANCELLATION, GONE, started, False),
    )
    for offset, (title, notification_type, change_data, starts_at, available) in enumerate(cases):
        event_id = await add_event(session_factory, 5300031 + offset, title, starts_at)
        await queue_night_changes(
            session_factory, clock, event_id, (notification_type, change_data)
        )
        await update_event(
            session_factory,
            event_id,
            is_available=available,
            state=EventState.ACTIVE if available else EventState.HIDDEN,
        )
        await rename_event(session_factory, event_id, f"{title}, renamed")
    clock.current = MORNING
    gateway = FakeGateway()

    result = await delivery_worker(session_factory, gateway, clock).run_batch()

    sent = [line for _, message in gateway.calls for line in message.splitlines() if "•" in line]
    assert sent == [
        "• New started, renamed",
        "• New available, renamed",
        "• Changed, renamed",
        "• Cancelled, renamed",
    ]
    assert result.sent == 1
    assert [status.value for status in await delivery_statuses(session_factory)] == [
        "sent",
        "skipped",
        "sent",
        "sent",
        "skipped",
        "skipped",
        "sent",
        "skipped",
        "skipped",
    ]


@pytest.mark.asyncio
async def test_new_event_whose_day_has_passed_is_not_announced(
    delivery_database: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    _, session_factory = delivery_database
    await add_user(session_factory, 4300041, SubscriptionMode.ALL)
    event_id = await add_event(
        session_factory,
        5300041,
        "Late show",
        datetime(2030, 1, 1, 18, 30, tzinfo=UTC),  # 23:30 Almaty
    )
    clock = FrozenClock(NIGHT)
    await queue_night_changes(
        session_factory, clock, event_id, (NotificationType.NEW_EVENT, {"new": True})
    )
    clock.current = MORNING
    gateway = FakeGateway()

    result = await delivery_worker(session_factory, gateway, clock).run_batch()

    assert gateway.calls == []
    assert result.skipped == 1


@pytest.mark.asyncio
async def test_new_event_changed_overnight_is_one_plain_announcement(
    delivery_database: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    _, session_factory = delivery_database
    await add_user(session_factory, 4300051, SubscriptionMode.ALL)
    event_id = await add_event(session_factory, 5300051, "Fresh", datetime(2030, 1, 5, tzinfo=UTC))
    clock = FrozenClock(NIGHT)
    await queue_night_changes(
        session_factory,
        clock,
        event_id,
        (NotificationType.NEW_EVENT, {"new": True, "classified_at": NIGHT.isoformat()}),
        (NotificationType.CANCELLATION, GONE),
        (NotificationType.IMPORTANT_CHANGE, {**BACK, "address": {"old": "A", "new": "B"}}),
    )
    clock.current = MORNING
    gateway = FakeGateway()

    await delivery_worker(session_factory, gateway, clock).run_batch()

    ((_, message),) = gateway.calls
    assert message == "🆕 Новые мероприятия\n\n• Fresh\n📅 05.01.2030 05:00"
    assert await delivery_statuses(session_factory) == [DeliveryStatus.SENT] * 3


@pytest.mark.asyncio
async def test_language_is_chosen_at_the_first_attempt_and_parts_survive_a_retry(
    delivery_database: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    _, session_factory = delivery_database
    user_id = await add_user(session_factory, 4300061, SubscriptionMode.ALL)
    clock = FrozenClock(datetime(2030, 1, 1, 7, tzinfo=UTC))
    event_ids = [
        await add_event(
            session_factory,
            5300061 + offset,
            letter * 60,
            datetime(2030, 1, 5 + offset, tzinfo=UTC),
        )
        for offset, letter in enumerate(("A", "B", "C"))
    ]
    for event_id in event_ids:
        await add_change(session_factory, event_id, 1, NotificationType.NEW_EVENT)
    await outbox_service(session_factory, clock).materialize()
    await set_locale(session_factory, user_id, Locale.KZ)
    await update_event(session_factory, event_ids[2], is_available=False)
    gateway = FakeGateway([101, TelegramSendError("network", transient=True), 102])
    worker = delivery_worker(session_factory, gateway, clock, text_limit=90)

    first = await worker.run_batch()
    waiting = await delivery_statuses(session_factory)
    await set_locale(session_factory, user_id, Locale.RU)
    for event_id in event_ids:
        await rename_event(session_factory, event_id, "Renamed")
        await update_event(session_factory, event_id, is_available=event_id == event_ids[2])
    clock.advance(timedelta(minutes=1))
    second = await worker.run_batch()

    messages = [message for _, message in gateway.calls]
    assert len(messages) == 3
    assert "A" * 60 in messages[0] and "B" * 60 in messages[1]
    header = LocalizationCatalog.load(PROJECT_ROOT / "locales").get(
        Locale.KZ, "notifications.new_events"
    )
    assert all(message.startswith(f"🆕 {header}") for message in messages)
    assert messages[2] == messages[1]
    assert (first.retrying, second.sent) == (1, 1)
    assert waiting == [DeliveryStatus.SENT, DeliveryStatus.RETRY_WAIT, DeliveryStatus.SKIPPED]
    assert await delivery_statuses(session_factory) == [
        DeliveryStatus.SENT,
        DeliveryStatus.SENT,
        DeliveryStatus.SKIPPED,
    ]


async def set_locale(
    session_factory: async_sessionmaker[AsyncSession], user_id: int, locale: Locale
) -> None:
    async with session_factory() as session:
        async with session.begin():
            await session.execute(update(User).where(User.id == user_id).values(locale=locale))


@pytest.mark.asyncio
async def test_permanent_error_leaves_skipped_deliveries_skipped(
    delivery_database: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    _, session_factory = delivery_database
    await add_user(session_factory, 4300071, SubscriptionMode.ALL)
    clock = FrozenClock(datetime(2030, 1, 1, 7, tzinfo=UTC))
    for offset, title in enumerate(("Shown", "Hidden")):
        await add_new_event_change(session_factory, 5300071 + offset, title)
    await outbox_service(session_factory, clock).materialize()
    async with session_factory() as session:
        hidden = await session.scalar(select(Event.id).where(Event.source_id == 5300072))
    assert hidden is not None
    await update_event(session_factory, hidden, is_available=False)
    gateway = FakeGateway([TelegramSendError("bad_request")])

    result = await delivery_worker(session_factory, gateway, clock).run_batch()

    assert result.failed == 1
    assert "Hidden" not in gateway.calls[0][1]
    assert await delivery_statuses(session_factory) == [
        DeliveryStatus.FAILED,
        DeliveryStatus.SKIPPED,
    ]


class CrashingGateway(FakeGateway):
    async def send_message(
        self, telegram_id: int, message: str, buttons: Sequence[EventButton] = ()
    ) -> int:
        await super().send_message(telegram_id, message, buttons)
        raise RuntimeError("process killed")


@pytest.mark.asyncio
async def test_crash_after_assembling_resumes_with_the_same_parts(
    delivery_database: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    _, session_factory = delivery_database
    await add_user(session_factory, 4300081, SubscriptionMode.ALL)
    clock = FrozenClock(datetime(2030, 1, 1, 7, tzinfo=UTC))
    event_id = await add_event(session_factory, 5300081, "First", datetime(2030, 1, 5, tzinfo=UTC))
    await add_change(session_factory, event_id, 1, NotificationType.NEW_EVENT)
    await outbox_service(session_factory, clock).materialize()
    await rename_event(session_factory, event_id, "Assembled")
    crashed = CrashingGateway()

    with pytest.raises(RuntimeError, match="process killed"):
        await delivery_worker(session_factory, crashed, clock).run_batch()
    await rename_event(session_factory, event_id, "Too late")
    clock.advance(timedelta(minutes=5))
    gateway = FakeGateway()
    result = await delivery_worker(session_factory, gateway, clock).run_batch()

    assert "Assembled" in crashed.calls[0][1]
    assert gateway.calls == crashed.calls
    assert result.sent == 1


@pytest.mark.asyncio
async def test_crash_before_assembling_assembles_again(
    delivery_database: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, session_factory = delivery_database
    await add_user(session_factory, 4300091, SubscriptionMode.ALL)
    clock = FrozenClock(datetime(2030, 1, 1, 7, tzinfo=UTC))
    event_id = await add_event(session_factory, 5300091, "First", datetime(2030, 1, 5, tzinfo=UTC))
    await add_change(session_factory, event_id, 1, NotificationType.NEW_EVENT)
    await outbox_service(session_factory, clock).materialize()
    gateway = FakeGateway()
    worker = delivery_worker(session_factory, gateway, clock)

    def crash(*_: object) -> None:
        raise RuntimeError("process killed")

    with monkeypatch.context() as patch:
        patch.setattr(DigestRenderer, "render", crash)
        with pytest.raises(RuntimeError, match="process killed"):
            await worker.run_batch()
    await rename_event(session_factory, event_id, "Second")
    clock.advance(timedelta(minutes=5))
    result = await worker.run_batch()

    assert result.sent == 1
    ((_, message),) = gateway.calls
    assert "Second" in message


@pytest.mark.asyncio
async def test_ready_batch_of_the_previous_version_is_sent_as_is_and_not_extended(
    delivery_database: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    _, session_factory = delivery_database
    user_id = await add_user(session_factory, 4300101, SubscriptionMode.ALL)
    clock = FrozenClock(NIGHT)
    service = outbox_service(session_factory, clock)
    await add_new_event_change(session_factory, 5300101, "Old")
    await service.materialize()
    async with session_factory() as session:
        async with session.begin():
            delivery_id = await session.scalar(select(NotificationDelivery.id))
            await session.execute(
                update(NotificationOutbox).values(
                    payload={
                        "version": 1,
                        "locale": "ru",
                        "chunks": [{"text": "Ready text", "delivery_ids": [delivery_id]}],
                    }
                )
            )
            await session.execute(update(Event).values(is_available=False))
    await add_new_event_change(session_factory, 5300102, "Joining")
    await service.materialize()
    clock.current = MORNING
    gateway = FakeGateway()

    result = await delivery_worker(session_factory, gateway, clock).run_batch()

    messages = [message for _, message in gateway.calls]
    assert len(messages) == 2
    assert messages[0] == "Ready text"
    assert "Joining" in messages[1]
    assert result.sent == 2
    assert [item.status for item in await user_outboxes(session_factory, user_id)] == [
        DeliveryStatus.SENT,
        DeliveryStatus.SENT,
    ]


@pytest.mark.asyncio
async def test_change_does_not_join_a_batch_claimed_at_the_same_moment(
    delivery_database: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    _, session_factory = delivery_database
    user_id = await add_user(session_factory, 4300111, SubscriptionMode.ALL)
    service = outbox_service(session_factory, FrozenClock(NIGHT))
    await add_new_event_change(session_factory, 5300111, "First")
    await service.materialize()
    await add_new_event_change(session_factory, 5300112, "Second")

    # The worker's claim holds the batch while a new delivery is looking for it.
    async with session_factory() as session:
        async with session.begin():
            claimed = await session.scalar(select(NotificationOutbox).with_for_update())
            assert claimed is not None
            joining = asyncio.create_task(service.materialize())
            await asyncio.sleep(0.2)
            assert not joining.done()
            claimed.status = DeliveryStatus.PROCESSING
    result = await asyncio.wait_for(joining, timeout=5)

    assert result.outboxes == 1
    old, new = await user_outboxes(session_factory, user_id)
    assert (old.status, new.status) == (DeliveryStatus.PROCESSING, DeliveryStatus.PENDING)
    async with session_factory() as session:
        outbox_ids = list(
            await session.scalars(
                select(NotificationDelivery.outbox_id).order_by(NotificationDelivery.id)
            )
        )
    assert outbox_ids == [old.id, new.id]


@pytest.mark.asyncio
async def test_delivery_never_joins_a_batch_of_another_user(
    delivery_database: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    _, session_factory = delivery_database
    user_id = await add_user(session_factory, 4300121, SubscriptionMode.ALL)
    other_id = await add_user(session_factory, 4300122, SubscriptionMode.NONE)
    async with session_factory() as session:
        async with session.begin():
            foreign = NotificationOutbox(
                user_id=other_id,
                batch_id=uuid4(),
                batch_key=f"quiet:{user_id}:{MORNING.isoformat()}:1",
                payload={"version": 1, "assembled": False},
                available_at=MORNING,
            )
            session.add(foreign)
            await session.flush()
            foreign_id = foreign.id
    await add_new_event_change(session_factory, 5300121, "Mine")

    await outbox_service(session_factory, FrozenClock(NIGHT)).materialize()

    async with session_factory() as session:
        outbox_id = await session.scalar(select(NotificationDelivery.outbox_id))
    assert outbox_id != foreign_id
    (own,) = await user_outboxes(session_factory, user_id)
    assert outbox_id == own.id


class BlockingGateway(FakeGateway):
    """Another worker blocks the user while this one waits for Telegram."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        user_id: int,
        error: TelegramSendError,
    ) -> None:
        super().__init__([error])
        self.session_factory = session_factory
        self.user_id = user_id

    async def send_message(
        self, telegram_id: int, message: str, buttons: Sequence[EventButton] = ()
    ) -> int:
        await set_outbox_status(self.session_factory, self.user_id, DeliveryStatus.BLOCKED)
        return await super().send_message(telegram_id, message, buttons)


@pytest.mark.parametrize("transient", [True, False])
@pytest.mark.asyncio
async def test_failed_send_does_not_change_a_batch_blocked_meanwhile(
    delivery_database: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    transient: bool,
) -> None:
    _, session_factory = delivery_database
    user_id = await add_user(session_factory, 4300131, SubscriptionMode.ALL)
    clock = FrozenClock(datetime(2030, 1, 1, 7, tzinfo=UTC))
    await add_new_event_change(session_factory, 5300131, "Blocked")
    await outbox_service(session_factory, clock).materialize()
    gateway = BlockingGateway(
        session_factory, user_id, TelegramSendError("error", transient=transient)
    )

    result = await delivery_worker(session_factory, gateway, clock).run_batch()

    (outbox,) = await user_outboxes(session_factory, user_id)
    assert outbox.status is DeliveryStatus.BLOCKED
    assert outbox.last_error_code is None
    assert result.retrying == 0


ADDRESS: dict[str, object] = {"address": {"old": "A", "new": "B"}}
FORMAT: dict[str, object] = {"format": {"old": "online", "new": "offline"}}
DAY = datetime(2030, 1, 1, 7, tzinfo=UTC)  # 12:00 Almaty


@pytest.mark.asyncio
async def test_change_invisible_to_the_user_is_skipped_and_the_other_language_gets_it(
    delivery_database: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    _, session_factory = delivery_database
    await add_user(session_factory, 4500901, SubscriptionMode.ALL)
    kz_user = await add_user(session_factory, 4500902, SubscriptionMode.ALL)
    async with session_factory() as session:
        async with session.begin():
            await session.execute(update(User).where(User.id == kz_user).values(locale=Locale.KZ))
    event_id = await add_event(session_factory, 5500901, "Same", DAY + timedelta(days=3))
    await add_change(
        session_factory,
        event_id,
        2,
        NotificationType.IMPORTANT_CHANGE,
        change_data={
            "titles": {"old": {"ru": "Same", "kz": "Ескі"}, "new": {"ru": "Same", "kz": "Жаңа"}}
        },
    )
    clock = FrozenClock(DAY)
    gateway = FakeGateway()
    await outbox_service(session_factory, clock).materialize()

    result = await delivery_worker(session_factory, gateway, clock).run_batch()

    ((telegram_id, message),) = gateway.calls
    assert telegram_id == 4500902
    assert message.endswith("Ескі → Жаңа")
    assert (result.sent, result.skipped) == (1, 1)


async def deliver(
    session_factory: async_sessionmaker[AsyncSession],
    clock: FrozenClock,
    gateway: FakeGateway | None = None,
) -> list[str]:
    """One run of the notifications job; returns the texts it tried to send."""
    gateway = gateway or FakeGateway()
    known = len(gateway.calls)
    await outbox_service(session_factory, clock).materialize()
    await delivery_worker(session_factory, gateway, clock).run_batch()
    return [message for _, message in gateway.calls[known:]]


async def send_without_new_changes(
    session_factory: async_sessionmaker[AsyncSession], clock: FrozenClock
) -> list[str]:
    """The worker's half of the job: a sync may commit just before it."""
    gateway = FakeGateway()
    await delivery_worker(session_factory, gateway, clock).run_batch()
    return [message for _, message in gateway.calls]


async def finish_classification(
    session_factory: async_sessionmaker[AsyncSession], event_id: int
) -> None:
    async with session_factory() as session:
        async with session.begin():
            await session.execute(
                update(EventClassification)
                .where(EventClassification.event_id == event_id)
                .values(status=ClassificationStatus.COMPLETED)
            )


@pytest.mark.asyncio
async def test_change_is_not_lost_when_the_return_is_not_in_the_batch_yet(
    delivery_database: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    _, session_factory = delivery_database
    user_id = await add_user(session_factory, 4500001, SubscriptionMode.ALL)
    event_id = await add_event(session_factory, 5500001, "Back", datetime(2030, 1, 5, tzinfo=UTC))
    clock = FrozenClock(NIGHT)
    await queue_night_changes(
        session_factory,
        clock,
        event_id,
        (NotificationType.IMPORTANT_CHANGE, ADDRESS),
        (NotificationType.CANCELLATION, GONE),
    )
    clock.current = MORNING
    await add_change(
        session_factory, event_id, 4, NotificationType.IMPORTANT_CHANGE, change_data=BACK
    )

    early = await send_without_new_changes(session_factory, clock)
    held = await delivery_statuses(session_factory)
    (emptied,) = await user_outboxes(session_factory, user_id)
    late = await deliver(session_factory, clock)

    assert early == []
    (message,) = late
    assert message.endswith(ADDRESS_LINE)
    assert held == [DeliveryStatus.PENDING] * 2
    assert emptied.status is DeliveryStatus.SKIPPED
    assert await delivery_statuses(session_factory) == [DeliveryStatus.SENT] * 3


@pytest.mark.asyncio
async def test_change_of_the_first_daytime_run_joins_the_waiting_night_batch(
    delivery_database: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    _, session_factory = delivery_database
    await add_user(session_factory, 4500011, SubscriptionMode.ALL)
    event_id = await add_event(session_factory, 5500011, "Back", datetime(2030, 1, 5, tzinfo=UTC))
    clock = FrozenClock(NIGHT)
    await queue_night_changes(
        session_factory,
        clock,
        event_id,
        (NotificationType.IMPORTANT_CHANGE, ADDRESS),
        (NotificationType.CANCELLATION, GONE),
    )
    clock.current = MORNING
    await add_change(
        session_factory, event_id, 4, NotificationType.IMPORTANT_CHANGE, change_data=BACK
    )

    (message,) = await deliver(session_factory, clock)

    assert message.endswith(ADDRESS_LINE)


@pytest.mark.parametrize("already_stored", [True, False])
@pytest.mark.asyncio
async def test_event_never_announced_is_not_cancelled(
    delivery_database: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    already_stored: bool,
) -> None:
    _, session_factory = delivery_database
    await add_user(session_factory, 4500021, SubscriptionMode.ALL)
    event_id = await add_event(session_factory, 5500021, "Fresh", datetime(2030, 1, 5, tzinfo=UTC))
    clock = FrozenClock(NIGHT)
    await queue_night_changes(
        session_factory, clock, event_id, (NotificationType.NEW_EVENT, {"new": True})
    )
    clock.current = MORNING
    await update_event(session_factory, event_id, is_available=False)

    async def store_cancellation() -> None:
        await add_change(
            session_factory, event_id, 3, NotificationType.CANCELLATION, change_data=GONE
        )

    if already_stored:
        await store_cancellation()
    early = await send_without_new_changes(session_factory, clock)
    if not already_stored:
        await store_cancellation()
    late = await deliver(session_factory, clock)

    assert (early, late) == ([], [])
    assert await delivery_statuses(session_factory) == [DeliveryStatus.SKIPPED] * 2


@pytest.mark.asyncio
async def test_returned_event_that_was_never_announced_is_announced_as_new_once(
    delivery_database: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    _, session_factory = delivery_database
    await add_user(session_factory, 4500031, SubscriptionMode.ALL)
    event_id = await add_event(session_factory, 5500031, "Fresh", datetime(2030, 1, 5, tzinfo=UTC))
    clock = FrozenClock(NIGHT)
    await queue_night_changes(
        session_factory,
        clock,
        event_id,
        (NotificationType.NEW_EVENT, {"new": True}),
        (NotificationType.CANCELLATION, GONE),
    )
    clock.current = MORNING
    await update_event(session_factory, event_id, is_available=False)
    hidden = await deliver(session_factory, clock)

    async def change(
        revision: int,
        notification_type: NotificationType,
        change_data: dict[str, object],
        available: bool,
    ) -> list[str]:
        await update_event(session_factory, event_id, is_available=available)
        await add_change(
            session_factory, event_id, revision, notification_type, change_data=change_data
        )
        return await deliver(session_factory, clock)

    returned = await change(4, NotificationType.IMPORTANT_CHANGE, BACK, True)
    (moved,) = await change(5, NotificationType.IMPORTANT_CHANGE, ADDRESS, True)
    (cancelled,) = await change(6, NotificationType.CANCELLATION, GONE, False)

    assert hidden == []
    assert returned == ["🆕 Новые мероприятия\n\n• Fresh\n📅 05.01.2030 05:00"]
    assert moved.endswith(ADDRESS_LINE)
    assert "Событие отменено" in cancelled


@pytest.mark.asyncio
async def test_held_delivery_is_sent_after_the_blocking_change_is_silenced(
    delivery_database: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    _, session_factory = delivery_database
    user_id = await add_user(session_factory, 4500041, SubscriptionMode.ALL)
    clock = FrozenClock(DAY)
    event_id = await add_event(session_factory, 5500041, "Soon", DAY + timedelta(minutes=20))
    await add_change(session_factory, event_id, 1, NotificationType.NEW_EVENT)
    await outbox_service(session_factory, clock).materialize()
    await add_change(
        session_factory,
        event_id,
        2,
        NotificationType.IMPORTANT_CHANGE,
        change_data=ADDRESS,
        created_at=DAY,
    )
    await add_unfinished_classification(session_factory, event_id)

    held = [await send_without_new_changes(session_factory, clock)]
    clock.advance(timedelta(minutes=29))
    held.append(await deliver(session_factory, clock))
    clock.advance(timedelta(minutes=1))
    released = await deliver(session_factory, clock)
    repeated = await deliver(session_factory, clock)

    assert held == [[], []]
    assert len(released) == 1 and "• Soon" in released[0]
    assert repeated == []
    assert await delivery_statuses(session_factory) == [DeliveryStatus.SENT]
    # The same delivery was bundled twice, so the finished batch repeats its key.
    emptied, sent = await user_outboxes(session_factory, user_id)
    assert (emptied.status, sent.status) == (DeliveryStatus.SKIPPED, DeliveryStatus.SENT)
    assert emptied.batch_key == sent.batch_key


@pytest.mark.asyncio
async def test_held_delivery_is_sent_when_the_blocking_change_is_for_other_users(
    delivery_database: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    _, session_factory = delivery_database
    await add_user(session_factory, 4500051, SubscriptionMode.CATEGORIES, (CategorySlug.AI_DATA,))
    await add_user(
        session_factory, 4500052, SubscriptionMode.CATEGORIES, (CategorySlug.MARKETING_SALES,)
    )
    clock = FrozenClock(DAY)
    event_id = await add_event(session_factory, 5500051, "Moved", datetime(2030, 1, 5, tzinfo=UTC))
    for revision, category, change_data, created_at in (
        (2, CategorySlug.AI_DATA, ADDRESS, DAY - timedelta(minutes=30)),
        (3, CategorySlug.MARKETING_SALES, FORMAT, DAY),
    ):
        await add_change(
            session_factory,
            event_id,
            revision,
            NotificationType.IMPORTANT_CHANGE,
            new_categories=(category,),
            change_data=change_data,
            created_at=created_at,
        )
    await add_unfinished_classification(session_factory, event_id)
    gateway = FakeGateway()

    held = await outbox_service(session_factory, clock).materialize()
    await finish_classification(session_factory, event_id)
    await deliver(session_factory, clock, gateway)

    assert (held.changes, held.deliveries, held.outboxes) == (1, 1, 0)
    messages = dict(gateway.calls)
    assert len(gateway.calls) == 2
    assert messages[4500051].endswith(ADDRESS_LINE)
    assert messages[4500052].endswith(FORMAT_LINE)


@pytest.mark.asyncio
async def test_free_delivery_is_bundled_by_a_run_without_new_changes(
    delivery_database: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    _, session_factory = delivery_database
    await add_user(session_factory, 4500061, SubscriptionMode.ALL)
    clock = FrozenClock(DAY)
    event_id = await add_event(session_factory, 5500061, "Moved", datetime(2030, 1, 5, tzinfo=UTC))
    await add_change(
        session_factory, event_id, 2, NotificationType.IMPORTANT_CHANGE, change_data=ADDRESS
    )
    service = outbox_service(session_factory, clock)
    await service.materialize()
    blocking = await add_change(
        session_factory, event_id, 3, NotificationType.IMPORTANT_CHANGE, change_data=FORMAT
    )
    held = await send_without_new_changes(session_factory, clock)
    async with session_factory() as session:
        async with session.begin():
            await session.execute(
                update(DomainChange)
                .where(DomainChange.id == blocking)
                .values(materialized_at=clock.now())
            )

    result = await service.materialize()

    assert held == []
    assert (result.changes, result.deliveries, result.outboxes) == (0, 0, 1)
    (message,) = await send_without_new_changes(session_factory, clock)
    assert message.endswith(ADDRESS_LINE)


@pytest.mark.asyncio
async def test_detached_delivery_gets_its_own_batch_while_the_first_one_is_retried(
    delivery_database: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    _, session_factory = delivery_database
    user_id = await add_user(session_factory, 4500071, SubscriptionMode.ALL)
    clock = FrozenClock(DAY)
    service = outbox_service(session_factory, clock)
    event_id = await add_event(session_factory, 5500071, "Held", datetime(2030, 1, 5, tzinfo=UTC))
    await add_change(session_factory, event_id, 1, NotificationType.NEW_EVENT)
    await service.materialize()
    await add_new_event_change(session_factory, 5500072, "Ready")
    joined = await service.materialize()
    await add_change(
        session_factory, event_id, 2, NotificationType.IMPORTANT_CHANGE, change_data=ADDRESS
    )
    gateway = FakeGateway([TelegramSendError("network", transient=True)])
    await delivery_worker(session_factory, gateway, clock).run_batch()
    # The blocking change brings the user nothing: the held delivery is bundled alone again.
    async with session_factory() as session:
        async with session.begin():
            await session.execute(update(DomainChange).values(materialized_at=clock.now()))

    second = await deliver(session_factory, clock)
    clock.advance(timedelta(minutes=1))
    retried = await deliver(session_factory, clock)

    assert joined.outboxes == 0
    ((_, first_message),) = gateway.calls
    assert "Ready" in first_message and "Held" not in first_message
    assert len(second) == 1 and "Held" in second[0] and "Ready" not in second[0]
    assert retried == [first_message]
    outboxes = await user_outboxes(session_factory, user_id)
    assert [item.status for item in outboxes] == [DeliveryStatus.SENT] * 2


class BreakingGateway(FakeGateway):
    """Breaks in an unexpected way while sending to one user."""

    def __init__(self, telegram_id: int, breakdown: Callable[[], Awaitable[None]]) -> None:
        super().__init__()
        self.telegram_id = telegram_id
        self.breakdown = breakdown

    async def send_message(
        self, telegram_id: int, message: str, buttons: Sequence[EventButton] = ()
    ) -> int:
        if telegram_id == self.telegram_id:
            await self.breakdown()
        return await super().send_message(telegram_id, message, buttons)


async def two_users_with_a_night_digest(
    session_factory: async_sessionmaker[AsyncSession], clock: FrozenClock
) -> tuple[int, int]:
    first = await add_user(session_factory, 4600001, SubscriptionMode.ALL)
    second = await add_user(session_factory, 4600002, SubscriptionMode.ALL)
    event_id = await add_event(session_factory, 5600001, "Moved", datetime(2030, 1, 5, tzinfo=UTC))
    await queue_night_changes(
        session_factory,
        clock,
        event_id,
        (NotificationType.IMPORTANT_CHANGE, ADDRESS),
        (NotificationType.IMPORTANT_CHANGE, FORMAT),
    )
    clock.current = MORNING
    return first, second


@pytest.mark.parametrize("trigger", ["gateway", "deleted_user"])
@pytest.mark.asyncio
async def test_unexpected_error_of_one_batch_does_not_stop_the_others(
    delivery_database: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    trigger: str,
) -> None:
    _, session_factory = delivery_database
    clock = FrozenClock(NIGHT)
    first, second = await two_users_with_a_night_digest(session_factory, clock)

    async def breakdown() -> None:
        if trigger == "gateway":
            raise ValueError("undecodable response")
        async with session_factory() as session:
            async with session.begin():
                await session.execute(delete(User).where(User.id == first))

    gateway = BreakingGateway(4600001, breakdown)

    with pytest.raises(ValueError if trigger == "gateway" else RuntimeError):
        await delivery_worker(session_factory, gateway, clock).run_batch()

    message = dict(gateway.calls)[4600002]
    assert message.endswith(f"{FORMAT_LINE}\n{ADDRESS_LINE}")
    (outbox,) = await user_outboxes(session_factory, second)
    assert outbox.status is DeliveryStatus.SENT


@pytest.mark.asyncio
async def test_cancellation_stops_the_run_at_once(
    delivery_database: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    _, session_factory = delivery_database
    clock = FrozenClock(NIGHT)
    await two_users_with_a_night_digest(session_factory, clock)

    async def breakdown() -> None:
        raise asyncio.CancelledError

    gateway = BreakingGateway(4600001, breakdown)

    with pytest.raises(asyncio.CancelledError):
        await delivery_worker(session_factory, gateway, clock).run_batch()

    assert gateway.calls == []


@pytest.mark.asyncio
async def test_cancellation_does_not_overtake_an_announcement_waiting_for_its_retry(
    delivery_database: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    _, session_factory = delivery_database
    await add_user(session_factory, 4600011, SubscriptionMode.ALL)
    clock = FrozenClock(DAY)
    event_id = await add_event(session_factory, 5600011, "Fresh", datetime(2030, 1, 5, tzinfo=UTC))
    await add_change(session_factory, event_id, 1, NotificationType.NEW_EVENT)
    gateway = FakeGateway([TelegramSendError("network", transient=True)])
    (announcement,) = await deliver(session_factory, clock, gateway)
    await update_event(session_factory, event_id, is_available=False)
    await add_change(session_factory, event_id, 2, NotificationType.CANCELLATION, change_data=GONE)

    waiting = await deliver(session_factory, clock)
    clock.advance(timedelta(minutes=1))
    retried = await deliver(session_factory, clock)
    released = await deliver(session_factory, clock)

    assert waiting == []
    assert retried == [announcement]
    assert len(released) == 1 and "Событие отменено" in released[0]


@pytest.mark.parametrize(
    "status",
    [
        DeliveryStatus.SENT,
        DeliveryStatus.SKIPPED,
        DeliveryStatus.FAILED,
        DeliveryStatus.BLOCKED,
    ],
)
@pytest.mark.parametrize("unfinished", [DeliveryStatus.RETRY_WAIT, DeliveryStatus.PROCESSING])
@pytest.mark.asyncio
async def test_delivery_held_by_an_unfinished_batch_is_released_with_it(
    delivery_database: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    unfinished: DeliveryStatus,
    status: DeliveryStatus,
) -> None:
    _, session_factory = delivery_database
    user_id = await add_user(session_factory, 4600021, SubscriptionMode.ALL)
    clock = FrozenClock(DAY)
    event_id = await add_event(session_factory, 5600021, "Moved", datetime(2030, 1, 5, tzinfo=UTC))
    await add_change(
        session_factory, event_id, 2, NotificationType.IMPORTANT_CHANGE, change_data=ADDRESS
    )
    await deliver(
        session_factory, clock, FakeGateway([TelegramSendError("network", transient=True)])
    )
    await set_outbox_status(session_factory, user_id, unfinished)
    await add_change(
        session_factory, event_id, 3, NotificationType.IMPORTANT_CHANGE, change_data=FORMAT
    )
    service = outbox_service(session_factory, clock)

    held = await service.materialize()
    still_held = await service.materialize()
    await set_outbox_status(session_factory, user_id, status)
    released = await service.materialize()

    assert (held.deliveries, held.outboxes, still_held.outboxes) == (1, 0, 0)
    assert (released.changes, released.outboxes) == (0, 1)
    (message,) = await send_without_new_changes(session_factory, clock)
    assert message.endswith(FORMAT_LINE)


@pytest.mark.asyncio
async def test_batch_lets_go_of_an_event_whose_earlier_message_has_just_failed(
    delivery_database: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    _, session_factory = delivery_database
    await add_user(session_factory, 4600031, SubscriptionMode.ALL)
    clock = FrozenClock(NIGHT)
    event_id = await add_event(session_factory, 5600031, "Fresh", datetime(2030, 1, 5, tzinfo=UTC))
    await queue_night_changes(
        session_factory, clock, event_id, (NotificationType.NEW_EVENT, {"new": True})
    )
    async with session_factory() as session:
        async with session.begin():
            delivery_id = await session.scalar(select(NotificationDelivery.id))
            chunk = {"text": "Ready announcement", "delivery_ids": [delivery_id]}
            await session.execute(
                update(NotificationOutbox).values(payload={"version": 1, "chunks": [chunk]})
            )
    await update_event(session_factory, event_id, is_available=False)
    await queue_night_changes(
        session_factory, clock, event_id, (NotificationType.CANCELLATION, GONE), first_revision=3
    )
    clock.current = MORNING

    first = await deliver(
        session_factory, clock, FakeGateway([TelegramSendError("network", transient=True)])
    )
    clock.advance(timedelta(minutes=1))
    retried = await deliver(session_factory, clock)
    released = await deliver(session_factory, clock)

    assert first == retried == ["Ready announcement"]
    assert len(released) == 1 and "Событие отменено" in released[0]


@pytest.mark.parametrize("returned", [True, False])
@pytest.mark.asyncio
async def test_event_whose_announcement_failed_is_still_unannounced(
    delivery_database: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    returned: bool,
) -> None:
    _, session_factory = delivery_database
    await add_user(session_factory, 4600041, SubscriptionMode.ALL)
    clock = FrozenClock(DAY)
    event_id = await add_event(session_factory, 5600041, "Fresh", datetime(2030, 1, 5, tzinfo=UTC))
    await add_change(session_factory, event_id, 1, NotificationType.NEW_EVENT)
    (announcement,) = await deliver(
        session_factory, clock, FakeGateway([TelegramSendError("bad_request")])
    )
    await update_event(session_factory, event_id, is_available=returned)
    await add_change(
        session_factory,
        event_id,
        2,
        NotificationType.IMPORTANT_CHANGE if returned else NotificationType.CANCELLATION,
        change_data=ADDRESS if returned else GONE,
    )

    later = await deliver(session_factory, clock)

    assert later == ([announcement] if returned else [])


UNDECODABLE = ValueError("undecodable response")


class ScriptedGateway(FakeGateway):
    """Every scripted error is raised after Telegram has accepted the message."""

    def __init__(self, *errors: Exception | None) -> None:
        super().__init__()
        self.errors = list(errors)

    async def send_message(
        self, telegram_id: int, message: str, buttons: Sequence[EventButton] = ()
    ) -> int:
        message_id = await super().send_message(telegram_id, message, buttons)
        error = self.errors.pop(0) if self.errors else None
        if error is not None:
            raise error
        return message_id


async def run_worker(worker: DeliveryWorker) -> str | None:
    """One run of the worker; returns the type of the error it raised."""
    try:
        await worker.run_batch()
    except Exception as error:
        return type(error).__name__
    return None


@pytest.mark.asyncio
async def test_digest_with_an_undecodable_reply_is_sent_twice_and_reported_once(
    delivery_database: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    _, session_factory = delivery_database
    await add_user(session_factory, 4700001, SubscriptionMode.ALL)
    clock = FrozenClock(DAY)
    event_id = await add_event(session_factory, 5700001, "Moved", datetime(2030, 1, 5, tzinfo=UTC))
    await add_change(
        session_factory, event_id, 2, NotificationType.IMPORTANT_CHANGE, change_data=ADDRESS
    )

    class Gateway(FakeGateway):
        async def send_message(
            self, telegram_id: int, message: str, buttons: Sequence[EventButton] = ()
        ) -> int:
            await super().send_message(telegram_id, message, buttons)
            if message.endswith(ADDRESS_LINE):
                raise UNDECODABLE
            return 1

    class AlertGateway:
        def __init__(self) -> None:
            self.messages: list[str] = []

        async def send_alert(self, text_value: str) -> int:
            self.messages.append(text_value)
            return len(self.messages)

    gateway, alert_gateway = Gateway(), AlertGateway()
    alerts = AdminAlertService(session_factory, alert_gateway, clock=clock)
    foundation = SimpleNamespace(
        outbox_service=outbox_service(session_factory, clock),
        reminder_service=ReminderService(session_factory, QUIET_HOURS, clock=clock),
        delivery_worker=delivery_worker(session_factory, gateway, clock),
    )
    jobs = RuntimeJobs(
        cast(Foundation, foundation),
        cast(OperationsService, None),
        alerts,
        RuntimeFailureAlertService(alert_gateway, clock=clock),
    )
    # A later change of the same event waits for the broken digest.
    await jobs.notifications()
    await add_change(
        session_factory, event_id, 3, NotificationType.IMPORTANT_CHANGE, change_data=FORMAT
    )
    for step in range(3 * 120):
        clock.advance(timedelta(seconds=30))
        await jobs.notifications()
        if step % 2:
            await alerts.refresh_operational()
            await alerts.dispatch()

    endings = [message.rpartition("\n")[2] for _, message in gateway.calls]
    assert endings == [ADDRESS_LINE, ADDRESS_LINE, FORMAT_LINE]
    (alert,) = alert_gateway.messages
    assert "outbox_prolonged_failure" in alert and "unexpected_error" in alert
    assert await delivery_statuses(session_factory) == [DeliveryStatus.FAILED, DeliveryStatus.SENT]


@pytest.mark.asyncio
async def test_unexpected_error_is_retried_in_five_minutes_and_fails_the_second_time(
    delivery_database: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    _, session_factory = delivery_database
    user_id = await add_user(session_factory, 4700011, SubscriptionMode.ALL)
    clock = FrozenClock(DAY)
    for offset, letter in enumerate(("A", "B", "C")):
        await add_new_event_change(session_factory, 5700011 + offset, letter * 60)
    await outbox_service(session_factory, clock).materialize()
    gateway = ScriptedGateway(None, UNDECODABLE, UNDECODABLE)
    worker = delivery_worker(session_factory, gateway, clock, text_limit=90)

    first = await run_worker(worker)
    (waiting,) = await user_outboxes(session_factory, user_id)
    waiting_statuses = await delivery_statuses(session_factory)
    clock.advance(timedelta(minutes=5) - timedelta(seconds=1))
    early = await worker.run_batch()
    clock.advance(timedelta(seconds=1))
    second = await run_worker(worker)
    clock.advance(timedelta(hours=1))
    late = await worker.run_batch()

    assert first == second == "ValueError"
    assert (waiting.status, waiting.last_error_code) == (
        DeliveryStatus.RETRY_WAIT,
        "unexpected_error",
    )
    assert waiting_statuses == [DeliveryStatus.SENT] + [DeliveryStatus.RETRY_WAIT] * 2
    assert early.claimed == late.claimed == 0
    # The acknowledged first part is never repeated, the third one is never reached.
    assert [message[-85:].count("B") for _, message in gateway.calls] == [0, 60, 60]
    (failed,) = await user_outboxes(session_factory, user_id)
    assert (failed.status, failed.last_error_code) == (DeliveryStatus.FAILED, "unexpected_error")
    assert failed.locked_at is None
    assert (
        await delivery_statuses(session_factory)
        == [DeliveryStatus.SENT] + [DeliveryStatus.FAILED] * 2
    )


@pytest.mark.asyncio
async def test_interrupted_digest_continues_after_one_unexpected_error(
    delivery_database: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    _, session_factory = delivery_database
    user_id = await add_user(session_factory, 4700021, SubscriptionMode.ALL)
    clock = FrozenClock(DAY)
    for offset, letter in enumerate(("A", "B", "C")):
        await add_new_event_change(session_factory, 5700021 + offset, letter * 60)
    await outbox_service(session_factory, clock).materialize()
    transient = TelegramSendError("network", transient=True)
    # A known Telegram error in between starts the count of unexpected ones again.
    gateway = ScriptedGateway(None, UNDECODABLE, transient, UNDECODABLE)
    worker = delivery_worker(session_factory, gateway, clock, text_limit=90)

    results = []
    for _ in range(4):
        results.append(await run_worker(worker))
        clock.advance(timedelta(minutes=5))

    assert results == ["ValueError", None, "ValueError", None]
    letters = [message.partition("• ")[2][0] for _, message in gateway.calls]
    assert letters == ["A", "B", "B", "B", "B", "C"]
    (outbox,) = await user_outboxes(session_factory, user_id)
    assert (outbox.status, outbox.last_error_code) == (DeliveryStatus.SENT, None)
    assert await delivery_statuses(session_factory) == [DeliveryStatus.SENT] * 3


@pytest.mark.parametrize("breakdowns", [1, 2])
@pytest.mark.asyncio
async def test_unexpected_error_during_assembly_is_retried_once(
    delivery_database: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    monkeypatch: pytest.MonkeyPatch,
    breakdowns: int,
) -> None:
    _, session_factory = delivery_database
    user_id = await add_user(session_factory, 4700031, SubscriptionMode.ALL)
    clock = FrozenClock(DAY)
    event_id = await add_event(session_factory, 5700031, "Fresh", datetime(2030, 1, 5, tzinfo=UTC))
    await add_change(session_factory, event_id, 1, NotificationType.NEW_EVENT)
    await outbox_service(session_factory, clock).materialize()
    gateway = FakeGateway()
    worker = delivery_worker(session_factory, gateway, clock)
    render = DigestRenderer.render
    left = breakdowns

    def breaking(
        self: DigestRenderer, entries: Sequence[DigestEntry], locale: Locale
    ) -> tuple[DigestChunk, ...]:
        nonlocal left
        if left:
            left -= 1
            raise KeyError("template")
        return render(self, entries, locale)

    monkeypatch.setattr(DigestRenderer, "render", breaking)

    first = await run_worker(worker)
    (waiting,) = await user_outboxes(session_factory, user_id)
    await update_event(session_factory, event_id, address="B")
    await add_change(
        session_factory, event_id, 2, NotificationType.IMPORTANT_CHANGE, change_data=ADDRESS
    )
    # The announcement is still unassembled, and nothing about the event may overtake it.
    held = await deliver(session_factory, clock)
    clock.advance(timedelta(minutes=5))
    second = await run_worker(worker)
    (message,) = await deliver(session_factory, clock)

    assert first == "KeyError"
    assert waiting.status is DeliveryStatus.RETRY_WAIT
    assert waiting.payload == {"version": 1, "assembled": False}
    assert held == []
    if breakdowns == 1:
        assert second is None
        ((_, announcement),) = gateway.calls
        assert announcement.startswith("🆕")
        assert message.endswith(ADDRESS_LINE)
    else:
        # The announcement is lost, so the change introduces the event.
        assert (second, gateway.calls) == ("KeyError", [])
        assert message.startswith("🆕")


@pytest.mark.asyncio
async def test_batch_keeps_its_lease_when_the_unexpected_error_cannot_be_stored(
    delivery_database: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    _, session_factory = delivery_database
    user_id = await add_user(session_factory, 4700041, SubscriptionMode.ALL)
    clock = FrozenClock(DAY)
    await add_new_event_change(session_factory, 5700041, "Fresh")
    await outbox_service(session_factory, clock).materialize()
    database_down = False

    def unreliable_factory() -> AsyncSession:
        if database_down:
            raise OSError("connection refused")
        return session_factory()

    class Gateway(FakeGateway):
        async def send_message(
            self, telegram_id: int, message: str, buttons: Sequence[EventButton] = ()
        ) -> int:
            nonlocal database_down
            await super().send_message(telegram_id, message, buttons)
            database_down = True
            raise UNDECODABLE

    worker = delivery_worker(
        cast("async_sessionmaker[AsyncSession]", unreliable_factory), Gateway(), clock
    )

    with pytest.raises(ValueError, match="undecodable"):
        await worker.run_batch()

    (outbox,) = await user_outboxes(session_factory, user_id)
    assert (outbox.status, outbox.last_error_code) == (DeliveryStatus.PROCESSING, None)
    assert await send_without_new_changes(session_factory, clock) == []
    clock.advance(timedelta(minutes=5))
    assert len(await send_without_new_changes(session_factory, clock)) == 1


@pytest.mark.asyncio
async def test_change_does_not_overtake_an_announcement_after_a_crash_before_assembly(
    delivery_database: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    _, session_factory = delivery_database
    await add_user(session_factory, 4700051, SubscriptionMode.ALL)
    clock = FrozenClock(DAY)
    event_id = await add_event(session_factory, 5700051, "Fresh", datetime(2030, 1, 5, tzinfo=UTC))
    await add_change(session_factory, event_id, 1, NotificationType.NEW_EVENT)
    await outbox_service(session_factory, clock).materialize()
    # The process dies right after the claim.
    await delivery_worker(session_factory, FakeGateway(), clock)._claim(50)
    clock.advance(timedelta(minutes=1))
    await add_change(
        session_factory, event_id, 2, NotificationType.IMPORTANT_CHANGE, change_data=ADDRESS
    )

    overtaking = await deliver(session_factory, clock)
    clock.advance(timedelta(minutes=4))
    (announcement,) = await deliver(session_factory, clock)
    (change,) = await deliver(session_factory, clock)

    assert overtaking == []
    assert announcement.startswith("🆕")
    assert change.endswith(ADDRESS_LINE)


@pytest.mark.asyncio
async def test_later_unassembled_batch_waits_for_the_earlier_one_but_not_the_other_way_round(
    delivery_database: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, session_factory = delivery_database
    user_id = await add_user(session_factory, 4700061, SubscriptionMode.ALL)
    clock = FrozenClock(DAY)
    event_id = await add_event(session_factory, 5700061, "Fresh", datetime(2030, 1, 5, tzinfo=UTC))
    await add_change(session_factory, event_id, 1, NotificationType.NEW_EVENT)
    await outbox_service(session_factory, clock).materialize()
    # Not available yet, so the next delivery gets its own batch.
    async with session_factory() as session:
        async with session.begin():
            await session.execute(
                update(NotificationOutbox).values(available_at=clock.now() + timedelta(hours=1))
            )
    await add_change(
        session_factory, event_id, 2, NotificationType.IMPORTANT_CHANGE, change_data=ADDRESS
    )
    await outbox_service(session_factory, clock).materialize()
    async with session_factory() as session:
        async with session.begin():
            await session.execute(update(NotificationOutbox).values(available_at=clock.now()))
    render = DigestRenderer.render

    def breaking(*_: object) -> None:
        monkeypatch.setattr(DigestRenderer, "render", render)
        raise KeyError("template")

    monkeypatch.setattr(DigestRenderer, "render", breaking)
    gateway = FakeGateway()

    error = await run_worker(delivery_worker(session_factory, gateway, clock))
    earlier, later = await user_outboxes(session_factory, user_id)
    clock.advance(timedelta(minutes=5))
    (announcement,) = await deliver(session_factory, clock)
    (change,) = await deliver(session_factory, clock)

    assert (error, gateway.calls) == ("KeyError", [])
    assert (earlier.status, later.status) == (DeliveryStatus.RETRY_WAIT, DeliveryStatus.SKIPPED)
    assert announcement.startswith("🆕")
    assert change.endswith(ADDRESS_LINE)


@pytest.mark.parametrize("returned", [True, False])
@pytest.mark.asyncio
async def test_event_announced_only_to_a_blocked_bot_is_still_unannounced(
    delivery_database: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    returned: bool,
) -> None:
    _, session_factory = delivery_database
    user_id = await add_user(session_factory, 4700071, SubscriptionMode.ALL)
    clock = FrozenClock(DAY)
    event_id = await add_event(session_factory, 5700071, "Fresh", datetime(2030, 1, 5, tzinfo=UTC))
    await add_change(session_factory, event_id, 1, NotificationType.NEW_EVENT)
    (announcement,) = await deliver(
        session_factory, clock, FakeGateway([TelegramSendError("forbidden", blocked=True)])
    )
    async with session_factory() as session:
        async with session.begin():
            await session.execute(update(User).where(User.id == user_id).values(is_active=True))
    await update_event(session_factory, event_id, is_available=returned)
    await add_change(
        session_factory,
        event_id,
        2,
        NotificationType.IMPORTANT_CHANGE if returned else NotificationType.CANCELLATION,
        change_data=ADDRESS if returned else GONE,
    )

    later = await deliver(session_factory, clock)

    assert later == ([announcement] if returned else [])


@pytest.mark.asyncio
async def test_digest_never_mixes_two_revisions_of_an_event(
    delivery_database: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, session_factory = delivery_database
    await add_user(session_factory, 4700081, SubscriptionMode.ALL)
    clock = FrozenClock(DAY)
    event_id = await add_event(session_factory, 5700081, "Old", datetime(2030, 1, 5, tzinfo=UTC))
    await add_change(session_factory, event_id, 1, NotificationType.NEW_EVENT)
    await outbox_service(session_factory, clock).materialize()
    read_batch = DigestAssembler._batch_rows

    async def sync_commits_after(session: AsyncSession, outbox_id: int) -> Sequence[Any]:
        rows = await read_batch(session, outbox_id)
        async with session_factory() as sync, sync.begin():
            await sync.execute(
                update(Event)
                .where(Event.id == event_id)
                .values(starts_at=datetime(2030, 1, 6, tzinfo=UTC))
            )
            await sync.execute(update(EventLocalization).values(title="New"))
        return rows

    monkeypatch.setattr(DigestAssembler, "_batch_rows", staticmethod(sync_commits_after))

    (message,) = await send_without_new_changes(session_factory, clock)

    assert message.endswith("• Old\n📅 05.01.2030 05:00")


async def mark_attendance(
    session_factory: async_sessionmaker[AsyncSession], clock: FrozenClock, *marks: tuple[int, int]
) -> None:
    service = AttendanceService(session_factory, clock=cast(Clock, clock))
    for user_id, event_id in marks:
        await service.set(user_id, event_id, going=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("program", [False, True])
async def test_attendee_is_told_about_changes_once_and_regardless_of_subscriptions(
    delivery_database: tuple[AsyncEngine, async_sessionmaker[AsyncSession]], program: bool
) -> None:
    _, session_factory = delivery_database
    stranger = await add_user(session_factory, 4600001, SubscriptionMode.NONE)
    subscriber = await add_user(session_factory, 4600002, SubscriptionMode.ALL)
    revoked = await add_user(session_factory, 4600003, SubscriptionMode.NONE)
    await add_user(session_factory, 4600004, SubscriptionMode.NONE)
    clock = FrozenClock(DAY)
    event_id = await add_event(session_factory, 5600001, "Meetup", DAY + timedelta(days=3))
    await mark_attendance(
        session_factory, clock, (stranger, event_id), (subscriber, event_id), (revoked, event_id)
    )
    async with session_factory() as session:
        async with session.begin():
            await session.execute(
                update(User).where(User.id == revoked).values(access_granted=False)
            )
            if program:
                # The source has renamed the type since: subscribers changed, attendees did not.
                await session.execute(
                    update(Event).where(Event.id == event_id).values(event_type="accelerator")
                )
    await add_change(
        session_factory, event_id, 2, NotificationType.IMPORTANT_CHANGE, change_data=ADDRESS
    )
    gateway = FakeGateway()

    await outbox_service(session_factory, clock).materialize()
    await delivery_worker(session_factory, gateway, clock).run_batch()

    assert sorted(telegram_id for telegram_id, _ in gateway.calls) == [4600001, 4600002]
    assert all(message.endswith(ADDRESS_LINE) for _, message in gateway.calls)


@pytest.mark.asyncio
async def test_attendee_without_a_subscription_gets_the_cancellation_but_no_announcement(
    delivery_database: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    _, session_factory = delivery_database
    user_id = await add_user(session_factory, 4600011, SubscriptionMode.NONE)
    clock = FrozenClock(DAY)
    event_id = await add_event(session_factory, 5600011, "Meetup", DAY + timedelta(days=3))
    await mark_attendance(session_factory, clock, (user_id, event_id))
    service = outbox_service(session_factory, clock)
    gateway = FakeGateway()
    worker = delivery_worker(session_factory, gateway, clock)

    await add_change(
        session_factory, event_id, 1, NotificationType.NEW_EVENT, change_data={"new": True}
    )
    await service.materialize()
    await worker.run_batch()
    assert gateway.calls == []

    async with session_factory() as session:
        async with session.begin():
            await session.execute(
                update(Event)
                .where(Event.id == event_id)
                .values(is_available=False, state=EventState.HIDDEN)
            )
    await add_change(session_factory, event_id, 2, NotificationType.CANCELLATION, change_data=GONE)
    await service.materialize()
    await worker.run_batch()

    ((_, message),) = gateway.calls
    assert "Событие отменено" in message


@pytest.mark.asyncio
async def test_lost_announcement_does_not_hide_the_cancellation_from_an_attendee(
    delivery_database: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    _, session_factory = delivery_database
    attendee = await add_user(session_factory, 4600021, SubscriptionMode.ALL)
    await add_user(session_factory, 4600022, SubscriptionMode.ALL)
    clock = FrozenClock(DAY)
    event_id = await add_event(session_factory, 5600021, "Meetup", DAY + timedelta(days=3))
    service = outbox_service(session_factory, clock)
    refused = TelegramSendError("bad_request")
    await add_change(
        session_factory, event_id, 1, NotificationType.NEW_EVENT, change_data={"new": True}
    )
    await service.materialize()
    await delivery_worker(session_factory, FakeGateway([refused, refused]), clock).run_batch()
    await mark_attendance(session_factory, clock, (attendee, event_id))
    async with session_factory() as session:
        async with session.begin():
            await session.execute(
                update(Event)
                .where(Event.id == event_id)
                .values(is_available=False, state=EventState.HIDDEN)
            )
    await add_change(session_factory, event_id, 2, NotificationType.CANCELLATION, change_data=GONE)
    gateway = FakeGateway()

    await service.materialize()
    await delivery_worker(session_factory, gateway, clock).run_batch()

    ((telegram_id, message),) = gateway.calls
    assert telegram_id == 4600021
    assert "Событие отменено" in message


@pytest.mark.asyncio
@pytest.mark.parametrize("cancelled", [True, False])
async def test_waiting_announcement_does_not_hide_a_change_from_an_attendee(
    delivery_database: tuple[AsyncEngine, async_sessionmaker[AsyncSession]], cancelled: bool
) -> None:
    _, session_factory = delivery_database
    attendee = await add_user(session_factory, 4600031, SubscriptionMode.ALL)
    clock = FrozenClock(NIGHT)
    event_id = await add_event(session_factory, 5600031, "Meetup", NIGHT + timedelta(days=3))
    # Found in the catalog and marked before the morning digest announces it.
    await mark_attendance(session_factory, clock, (attendee, event_id))
    if cancelled:
        await update_event(session_factory, event_id, is_available=False, state=EventState.HIDDEN)
    change = (
        (NotificationType.CANCELLATION, GONE)
        if cancelled
        else (NotificationType.IMPORTANT_CHANGE, ADDRESS)
    )
    await queue_night_changes(
        session_factory,
        clock,
        event_id,
        (NotificationType.NEW_EVENT, {"new": True}),
        change,
        first_revision=1,
    )
    clock.current = MORNING
    gateway = FakeGateway()

    await delivery_worker(session_factory, gateway, clock).run_batch()

    ((_, message),) = gateway.calls
    assert ("Событие отменено" if cancelled else ADDRESS_LINE) in message
    assert "Новые мероприятия" not in message


@pytest.mark.asyncio
@pytest.mark.parametrize("returned", [False, True])
async def test_change_shows_the_latest_value_even_if_the_last_change_is_for_others(
    delivery_database: tuple[AsyncEngine, async_sessionmaker[AsyncSession]], returned: bool
) -> None:
    _, session_factory = delivery_database
    await add_user(session_factory, 4600041, SubscriptionMode.CATEGORIES, (CategorySlug.AI_DATA,))
    clock = FrozenClock(NIGHT)
    event_id = await add_event(session_factory, 5600041, "Meetup", NIGHT + timedelta(days=3))
    service = outbox_service(session_factory, clock)
    await add_change(
        session_factory,
        event_id,
        2,
        NotificationType.IMPORTANT_CHANGE,
        old_categories=(CategorySlug.AI_DATA,),
        new_categories=(CategorySlug.OTHER,),
        change_data=ADDRESS,
    )
    await service.materialize()
    await add_change(
        session_factory,
        event_id,
        3,
        NotificationType.IMPORTANT_CHANGE,
        old_categories=(CategorySlug.OTHER,),
        new_categories=(CategorySlug.OTHER,),
        change_data={"address": {"old": "B", "new": "A" if returned else "C"}, **FORMAT},
    )
    await service.materialize()
    clock.current = MORNING
    gateway = FakeGateway()

    await delivery_worker(session_factory, gateway, clock).run_batch()

    if returned:
        assert gateway.calls == []
    else:
        ((_, message),) = gateway.calls
        assert message.endswith("📍 Адрес: A → C")
        assert FORMAT_LINE not in message
