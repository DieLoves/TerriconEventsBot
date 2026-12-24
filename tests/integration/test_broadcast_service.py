from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import cast
from uuid import uuid4

import pytest
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from terricon_events_bot.application.broadcasts import (
    BroadcastGateway,
    BroadcastService,
    BroadcastWorker,
    Clock,
)
from terricon_events_bot.application.notifications import TelegramSendError
from terricon_events_bot.domain.enums import (
    BroadcastAudience,
    BroadcastStatus,
    DeliveryStatus,
    Locale,
)
from terricon_events_bot.infrastructure.database import create_engine, create_session_factory
from terricon_events_bot.infrastructure.models import (
    Broadcast,
    BroadcastDelivery,
    FsmState,
    NotificationOutbox,
    User,
)

pytestmark = pytest.mark.postgres

ADMIN_CHAT = -1_001_234


class FrozenClock:
    def __init__(self, current: datetime) -> None:
        self.current = current

    def now(self) -> datetime:
        return self.current


class FakeGateway:
    def __init__(self, outcomes: list[int | TelegramSendError] | None = None) -> None:
        self.outcomes = list(outcomes or [])
        self.calls: list[tuple[str, int, str]] = []
        self.reports: list[tuple[int, str]] = []
        self.next_id = 100

    async def send_message(self, telegram_id: int, text_value: str) -> int:
        return await self._send("text", telegram_id, text_value)

    async def send_photo(self, telegram_id: int, telegram_file_id: str) -> int:
        return await self._send("photo", telegram_id, telegram_file_id)

    async def send_report(self, admin_telegram_id: int, text_value: str) -> int:
        self.reports.append((admin_telegram_id, text_value))
        self.next_id += 1
        return self.next_id

    async def _send(self, kind: str, telegram_id: int, value: str) -> int:
        self.calls.append((kind, telegram_id, value))
        if self.outcomes:
            outcome = self.outcomes.pop(0)
            if isinstance(outcome, TelegramSendError):
                raise outcome
            return outcome
        self.next_id += 1
        return self.next_id


class LockCheckingGateway(FakeGateway):
    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        super().__init__()
        self._session_factory = session_factory

    async def send_report(self, admin_telegram_id: int, text_value: str) -> int:
        async with self._session_factory() as session:
            async with session.begin():
                await session.scalar(select(Broadcast).with_for_update(nowait=True))
        return await super().send_report(admin_telegram_id, text_value)


class FailingReportGateway(FakeGateway):
    async def send_report(self, admin_telegram_id: int, text_value: str) -> int:
        raise TelegramSendError("report_network", transient=True)


@pytest.fixture
async def broadcast_database(
    migrated_database_url: str,
) -> AsyncIterator[tuple[AsyncEngine, async_sessionmaker[AsyncSession]]]:
    engine = create_engine(migrated_database_url)
    async with engine.begin() as connection:
        await connection.execute(text("TRUNCATE TABLE users, broadcasts RESTART IDENTITY CASCADE"))
    try:
        yield engine, create_session_factory(engine)
    finally:
        async with engine.begin() as connection:
            await connection.execute(
                text("TRUNCATE TABLE users, broadcasts RESTART IDENTITY CASCADE")
            )
        await engine.dispose()


async def add_user(
    session_factory: async_sessionmaker[AsyncSession],
    telegram_id: int,
    locale: Locale,
    *,
    active: bool = True,
) -> int:
    async with session_factory() as session:
        async with session.begin():
            user = User(
                telegram_id=telegram_id,
                locale=locale,
                is_active=active,
                access_granted=True,
                onboarding_completed=True,
            )
            session.add(user)
            await session.flush()
            return user.id


async def switch_language(
    session_factory: async_sessionmaker[AsyncSession], user_id: int, locale: Locale
) -> None:
    async with session_factory() as session:
        async with session.begin():
            await session.execute(update(User).where(User.id == user_id).values(locale=locale))


async def stored_locale(session_factory: async_sessionmaker[AsyncSession]) -> Locale | None:
    async with session_factory() as session:
        return await session.scalar(select(BroadcastDelivery.locale))


@pytest.mark.asyncio
async def test_broadcast_materializes_localized_audience_and_concurrent_workers(
    broadcast_database: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    _, session_factory = broadcast_database
    await add_user(session_factory, 7_200_001, Locale.RU)
    await add_user(session_factory, 7_200_002, Locale.KZ)
    await add_user(session_factory, 7_200_003, Locale.RU, active=False)
    clock = FrozenClock(datetime(2030, 1, 1, 12, tzinfo=UTC))
    service = BroadcastService(session_factory, clock=cast(Clock, clock))
    draft = await service.create_draft(9_000_001, BroadcastAudience.BOTH, chat_id=ADMIN_CHAT)
    await service.set_body(draft.broadcast_id, Locale.RU, "RU body")
    await service.set_body(draft.broadcast_id, Locale.KZ, "KZ body")
    report = await service.confirm(draft.broadcast_id)
    gateway = FakeGateway()
    workers = [
        BroadcastWorker(
            session_factory,
            cast(BroadcastGateway, gateway),
            clock=cast(Clock, clock),
        )
        for _ in range(2)
    ]

    results = await asyncio.gather(*(worker.run_batch(limit=1) for worker in workers))
    completed = await service.report(draft.broadcast_id)

    assert report.total == 2
    assert sum(result.claimed for result in results) == 2
    assert completed is not None
    assert completed.status is BroadcastStatus.COMPLETED
    assert completed.sent == 2
    assert len(gateway.reports) == 1
    assert "Доставлено: 2" in gateway.reports[0][1]
    assert {(telegram_id, body) for _, telegram_id, body in gateway.calls} == {
        (7_200_001, "RU body"),
        (7_200_002, "KZ body"),
    }


@pytest.mark.asyncio
async def test_broadcast_resumes_after_partial_delivery_and_stale_lease(
    broadcast_database: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    _, session_factory = broadcast_database
    await add_user(session_factory, 7_200_004, Locale.RU)
    clock = FrozenClock(datetime(2030, 1, 1, 12, tzinfo=UTC))
    service = BroadcastService(session_factory, clock=cast(Clock, clock))
    draft = await service.create_draft(9_000_001, BroadcastAudience.RU, chat_id=ADMIN_CHAT)
    body = "A" * 5000
    await service.set_body(draft.broadcast_id, Locale.RU, body)
    await service.set_photo(draft.broadcast_id, "photo-id")
    await service.confirm(draft.broadcast_id)
    first_gateway = FakeGateway(
        [
            11,
            12,
            TelegramSendError("network", transient=True),
        ]
    )
    first_worker = BroadcastWorker(
        session_factory,
        cast(BroadcastGateway, first_gateway),
        clock=cast(Clock, clock),
    )

    first = await first_worker.run_batch()
    async with session_factory() as session:
        delivery = await session.scalar(select(BroadcastDelivery))
        assert delivery is not None
        assert delivery.telegram_message_ids == [11, 12]
        assert delivery.status is DeliveryStatus.RETRY_WAIT

    clock.current += timedelta(minutes=10)
    second_gateway = FakeGateway([13])
    restarted = BroadcastWorker(
        session_factory,
        cast(BroadcastGateway, second_gateway),
        clock=cast(Clock, clock),
    )
    second = await restarted.run_batch()

    assert first.retrying == 1
    assert second.sent == 1
    assert second_gateway.calls == [("text", 7_200_004, "A" * 1000)]
    assert len(second_gateway.reports) == 1
    report = await service.report(draft.broadcast_id)
    assert report is not None and report.transient == 1
    assert "временных ошибок: 1" in second_gateway.reports[0][1]


@pytest.mark.asyncio
async def test_telegram_block_closes_all_pending_broadcasts_for_user(
    broadcast_database: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    _, session_factory = broadcast_database
    user_id = await add_user(session_factory, 7_200_005, Locale.RU)
    clock = FrozenClock(datetime(2030, 1, 1, 12, tzinfo=UTC))
    service = BroadcastService(session_factory, clock=cast(Clock, clock))
    broadcast_ids: list[int] = []
    for body in ("First", "Second"):
        draft = await service.create_draft(
            9_000_001 + len(broadcast_ids), BroadcastAudience.RU, chat_id=ADMIN_CHAT
        )
        await service.set_body(draft.broadcast_id, Locale.RU, body)
        await service.confirm(draft.broadcast_id)
        broadcast_ids.append(draft.broadcast_id)
    async with session_factory() as session:
        async with session.begin():
            session.add(
                NotificationOutbox(
                    user_id=user_id,
                    batch_id=uuid4(),
                    batch_key="broadcast-block-active-outbox",
                    status=DeliveryStatus.PROCESSING,
                    payload={"version": 1, "chunks": []},
                    available_at=clock.current,
                    locked_at=clock.current,
                )
            )
    gateway = FakeGateway([TelegramSendError("forbidden", blocked=True)])
    worker = BroadcastWorker(
        session_factory,
        cast(BroadcastGateway, gateway),
        clock=cast(Clock, clock),
    )

    result = await worker.run_batch(limit=1)

    async with session_factory() as session:
        user = await session.get(User, user_id)
        deliveries = (await session.scalars(select(BroadcastDelivery))).all()
        broadcasts = (await session.scalars(select(Broadcast))).all()
        outbox = await session.scalar(select(NotificationOutbox))
    assert result.blocked == 1
    assert user is not None and not user.is_active
    assert {delivery.status for delivery in deliveries} == {DeliveryStatus.BLOCKED}
    assert {broadcast.status for broadcast in broadcasts} == {BroadcastStatus.COMPLETED}
    assert outbox is not None and outbox.status is DeliveryStatus.BLOCKED
    assert outbox.locked_at is None


@pytest.mark.asyncio
async def test_processing_delivery_without_lease_is_recovered_after_upgrade(
    broadcast_database: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    _, session_factory = broadcast_database
    await add_user(session_factory, 7_200_006, Locale.RU)
    clock = FrozenClock(datetime(2030, 1, 1, 12, tzinfo=UTC))
    service = BroadcastService(session_factory, clock=cast(Clock, clock))
    draft = await service.create_draft(9_000_010, BroadcastAudience.RU, chat_id=ADMIN_CHAT)
    await service.set_body(draft.broadcast_id, Locale.RU, "Recovered")
    await service.confirm(draft.broadcast_id)
    async with session_factory() as session:
        async with session.begin():
            await session.execute(
                update(BroadcastDelivery).values(
                    status=DeliveryStatus.PROCESSING,
                    locked_at=None,
                )
            )
            await session.execute(
                update(Broadcast)
                .where(Broadcast.id == draft.broadcast_id)
                .values(status=BroadcastStatus.RUNNING)
            )
    gateway = FakeGateway()
    worker = BroadcastWorker(
        session_factory,
        cast(BroadcastGateway, gateway),
        clock=cast(Clock, clock),
    )

    result = await worker.run_batch()

    assert result.sent == 1
    assert gateway.calls == [("text", 7_200_006, "Recovered")]


@pytest.mark.asyncio
async def test_completed_report_is_sent_without_holding_broadcast_transaction(
    broadcast_database: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    _, session_factory = broadcast_database
    clock = FrozenClock(datetime(2030, 1, 1, 12, tzinfo=UTC))
    service = BroadcastService(session_factory, clock=cast(Clock, clock))
    draft = await service.create_draft(9_000_020, BroadcastAudience.RU, chat_id=ADMIN_CHAT)
    await service.set_body(draft.broadcast_id, Locale.RU, "No recipients")
    await service.confirm(draft.broadcast_id)
    gateway = LockCheckingGateway(session_factory)
    worker = BroadcastWorker(
        session_factory,
        cast(BroadcastGateway, gateway),
        clock=cast(Clock, clock),
    )

    await worker.run_batch()

    async with session_factory() as session:
        broadcast = await session.get(Broadcast, draft.broadcast_id)
    assert len(gateway.reports) == 1
    assert broadcast is not None and broadcast.report_sent_at == clock.current
    assert broadcast.report_locked_at is None


@pytest.mark.asyncio
async def test_failed_completed_report_is_retried_after_stale_lease(
    broadcast_database: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    _, session_factory = broadcast_database
    clock = FrozenClock(datetime(2030, 1, 1, 12, tzinfo=UTC))
    service = BroadcastService(session_factory, clock=cast(Clock, clock))
    draft = await service.create_draft(9_000_021, BroadcastAudience.RU, chat_id=ADMIN_CHAT)
    await service.set_body(draft.broadcast_id, Locale.RU, "Retry report")
    await service.confirm(draft.broadcast_id)

    failed_worker = BroadcastWorker(
        session_factory,
        cast(BroadcastGateway, FailingReportGateway()),
        clock=cast(Clock, clock),
    )
    await failed_worker.run_batch()
    gateway = FakeGateway()
    restarted = BroadcastWorker(
        session_factory,
        cast(BroadcastGateway, gateway),
        clock=cast(Clock, clock),
    )
    await restarted.run_batch()
    assert gateway.reports == []

    clock.current += timedelta(minutes=6)
    await restarted.run_batch()

    assert len(gateway.reports) == 1


class UndecodableReportGateway(FakeGateway):
    """Telegram shows the report to the admin, but its answer cannot be parsed."""

    async def send_report(self, admin_telegram_id: int, text_value: str) -> int:
        await super().send_report(admin_telegram_id, text_value)
        raise ValueError("undecodable response")


@pytest.mark.asyncio
async def test_report_with_an_undecodable_answer_is_sent_twice_at_most(
    broadcast_database: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    _, session_factory = broadcast_database
    clock = FrozenClock(datetime(2030, 1, 1, 12, tzinfo=UTC))
    service = BroadcastService(session_factory, clock=cast(Clock, clock))
    draft = await service.create_draft(9_000_022, BroadcastAudience.RU, chat_id=ADMIN_CHAT)
    await service.set_body(draft.broadcast_id, Locale.RU, "No recipients")
    await service.confirm(draft.broadcast_id)
    gateway = UndecodableReportGateway()
    worker = BroadcastWorker(
        session_factory, cast(BroadcastGateway, gateway), clock=cast(Clock, clock)
    )

    failures = 0
    for _ in range(6):
        try:
            await worker.run_batch()
        except ValueError:
            failures += 1
        clock.current += timedelta(minutes=6)

    assert len(gateway.reports) == failures == 2


@pytest.mark.asyncio
async def test_single_locale_broadcast_keeps_confirmed_audience_language(
    broadcast_database: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    _, session_factory = broadcast_database
    user_id = await add_user(session_factory, 7_200_007, Locale.RU)
    clock = FrozenClock(datetime(2030, 1, 1, 12, tzinfo=UTC))
    service = BroadcastService(session_factory, clock=cast(Clock, clock))
    draft = await service.create_draft(9_000_022, BroadcastAudience.RU, chat_id=ADMIN_CHAT)
    await service.set_body(draft.broadcast_id, Locale.RU, "RU audience")
    await service.confirm(draft.broadcast_id)
    async with session_factory() as session:
        async with session.begin():
            user = await session.get(User, user_id, with_for_update=True)
            assert user is not None
            user.locale = Locale.KZ
    gateway = FakeGateway()
    worker = BroadcastWorker(
        session_factory,
        cast(BroadcastGateway, gateway),
        clock=cast(Clock, clock),
    )

    result = await worker.run_batch()

    assert result.sent == 1
    assert gateway.calls == [("text", 7_200_007, "RU audience")]
    assert await stored_locale(session_factory) is Locale.RU


_RU_PARTS = ("Ж" * 4000, "Ю" * 1000)
_KZ_PARTS = ("Қ" * 700,)


@pytest.mark.asyncio
@pytest.mark.parametrize("parts_before_failure", [0, 1])
async def test_language_switch_between_retries_keeps_the_text_of_the_first_attempt(
    broadcast_database: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    parts_before_failure: int,
) -> None:
    _, session_factory = broadcast_database
    user_id = await add_user(session_factory, 7_200_008, Locale.RU)
    clock = FrozenClock(datetime(2030, 1, 1, 12, tzinfo=UTC))
    service = BroadcastService(session_factory, clock=cast(Clock, clock))
    draft = await service.create_draft(9_000_023, BroadcastAudience.BOTH, chat_id=ADMIN_CHAT)
    await service.set_body(draft.broadcast_id, Locale.RU, "".join(_RU_PARTS))
    await service.set_body(draft.broadcast_id, Locale.KZ, "".join(_KZ_PARTS))
    await service.confirm(draft.broadcast_id)
    failing = FakeGateway(
        [*range(11, 11 + parts_before_failure), TelegramSendError("network", transient=True)]
    )
    await BroadcastWorker(
        session_factory, cast(BroadcastGateway, failing), clock=cast(Clock, clock)
    ).run_batch()
    await switch_language(session_factory, user_id, Locale.KZ)
    clock.current += timedelta(minutes=10)
    gateway = FakeGateway()

    result = await BroadcastWorker(
        session_factory, cast(BroadcastGateway, gateway), clock=cast(Clock, clock)
    ).run_batch()

    assert result.sent == 1
    assert [value for _, _, value in gateway.calls] == list(_RU_PARTS[parts_before_failure:])
    assert await stored_locale(session_factory) is Locale.RU


@pytest.mark.asyncio
async def test_broadcast_language_is_chosen_at_the_first_claim_not_at_confirmation(
    broadcast_database: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    _, session_factory = broadcast_database
    user_id = await add_user(session_factory, 7_200_009, Locale.RU)
    clock = FrozenClock(datetime(2030, 1, 1, 12, tzinfo=UTC))
    service = BroadcastService(session_factory, clock=cast(Clock, clock))
    draft = await service.create_draft(9_000_024, BroadcastAudience.BOTH, chat_id=ADMIN_CHAT)
    await service.set_body(draft.broadcast_id, Locale.RU, "RU body")
    await service.set_body(draft.broadcast_id, Locale.KZ, "KZ body")
    await service.confirm(draft.broadcast_id)
    assert await stored_locale(session_factory) is None
    await switch_language(session_factory, user_id, Locale.KZ)
    gateway = FakeGateway()

    await BroadcastWorker(
        session_factory, cast(BroadcastGateway, gateway), clock=cast(Clock, clock)
    ).run_batch()

    assert gateway.calls == [("text", 7_200_009, "KZ body")]
    assert await stored_locale(session_factory) is Locale.KZ


@pytest.mark.asyncio
async def test_stale_processing_delivery_keeps_the_language_of_the_first_claim(
    broadcast_database: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    _, session_factory = broadcast_database
    user_id = await add_user(session_factory, 7_200_011, Locale.RU)
    clock = FrozenClock(datetime(2030, 1, 1, 12, tzinfo=UTC))
    service = BroadcastService(session_factory, clock=cast(Clock, clock))
    draft = await service.create_draft(9_000_026, BroadcastAudience.BOTH, chat_id=ADMIN_CHAT)
    await service.set_body(draft.broadcast_id, Locale.RU, "RU body")
    await service.set_body(draft.broadcast_id, Locale.KZ, "KZ body")
    await service.confirm(draft.broadcast_id)
    # The process stops right after the claim.
    stopped = BroadcastWorker(
        session_factory, cast(BroadcastGateway, FakeGateway()), clock=cast(Clock, clock)
    )
    assert len(await stopped._claim(1)) == 1
    await switch_language(session_factory, user_id, Locale.KZ)
    clock.current += timedelta(minutes=6)
    gateway = FakeGateway()

    await BroadcastWorker(
        session_factory, cast(BroadcastGateway, gateway), clock=cast(Clock, clock)
    ).run_batch()

    assert gateway.calls == [("text", 7_200_011, "RU body")]


@pytest.mark.asyncio
async def test_delivery_started_before_the_upgrade_takes_the_current_language_once(
    broadcast_database: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    _, session_factory = broadcast_database
    user_id = await add_user(session_factory, 7_200_010, Locale.KZ)
    clock = FrozenClock(datetime(2030, 1, 1, 12, tzinfo=UTC))
    service = BroadcastService(session_factory, clock=cast(Clock, clock))
    draft = await service.create_draft(9_000_025, BroadcastAudience.BOTH, chat_id=ADMIN_CHAT)
    await service.set_body(draft.broadcast_id, Locale.RU, "".join(_RU_PARTS))
    await service.set_body(draft.broadcast_id, Locale.KZ, "Қ" * 5000)
    await service.confirm(draft.broadcast_id)
    # The previous version left a half-sent delivery without a stored language.
    async with session_factory() as session:
        async with session.begin():
            await session.execute(
                update(BroadcastDelivery).values(
                    status=DeliveryStatus.RETRY_WAIT,
                    attempts=1,
                    telegram_message_ids=[11],
                    next_attempt_at=clock.current,
                )
            )
    failing = FakeGateway([TelegramSendError("network", transient=True)])
    await BroadcastWorker(
        session_factory, cast(BroadcastGateway, failing), clock=cast(Clock, clock)
    ).run_batch()
    await switch_language(session_factory, user_id, Locale.RU)
    clock.current += timedelta(minutes=10)
    gateway = FakeGateway()

    result = await BroadcastWorker(
        session_factory, cast(BroadcastGateway, gateway), clock=cast(Clock, clock)
    ).run_batch()

    assert result.sent == 1
    assert [value for _, _, value in gateway.calls] == ["Қ" * 1000]
    assert await stored_locale(session_factory) is Locale.KZ


UNDECODABLE = ValueError("undecodable response")


class ScriptedGateway(FakeGateway):
    """Raises the scripted errors of one user after Telegram has accepted the message."""

    def __init__(self, telegram_id: int, *errors: Exception | None) -> None:
        super().__init__()
        self.telegram_id = telegram_id
        self.errors = list(errors)

    async def _send(self, kind: str, telegram_id: int, value: str) -> int:
        message_id = await super()._send(kind, telegram_id, value)
        error = self.errors.pop(0) if telegram_id == self.telegram_id and self.errors else None
        if error is not None:
            raise error
        return message_id


async def confirmed_broadcast(
    session_factory: async_sessionmaker[AsyncSession], clock: FrozenClock, body: str
) -> int:
    service = BroadcastService(session_factory, clock=cast(Clock, clock))
    draft = await service.create_draft(9_000_031, BroadcastAudience.RU, chat_id=ADMIN_CHAT)
    await service.set_body(draft.broadcast_id, Locale.RU, body)
    await service.confirm(draft.broadcast_id)
    return draft.broadcast_id


async def stored_delivery(
    session_factory: async_sessionmaker[AsyncSession], user_id: int
) -> BroadcastDelivery:
    async with session_factory() as session:
        delivery = await session.scalar(
            select(BroadcastDelivery).where(BroadcastDelivery.user_id == user_id)
        )
    assert delivery is not None
    return delivery


async def run_worker(worker: BroadcastWorker) -> str | None:
    """One run of the worker; returns the type of the error it raised."""
    try:
        await worker.run_batch()
    except Exception as error:
        return type(error).__name__
    return None


@pytest.mark.asyncio
async def test_broken_recipient_gets_two_copies_and_does_not_stop_the_broadcast(
    broadcast_database: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    _, session_factory = broadcast_database
    broken = await add_user(session_factory, 7_200_101, Locale.RU)
    for telegram_id in (7_200_102, 7_200_103):
        await add_user(session_factory, telegram_id, Locale.RU)
    clock = FrozenClock(datetime(2030, 1, 1, 12, tzinfo=UTC))
    broadcast_id = await confirmed_broadcast(session_factory, clock, "Hello")
    gateway = ScriptedGateway(7_200_101, *[UNDECODABLE] * 100)
    worker = BroadcastWorker(
        session_factory, cast(BroadcastGateway, gateway), clock=cast(Clock, clock)
    )

    first = await run_worker(worker)
    first_calls = [telegram_id for _, telegram_id, _ in gateway.calls]
    waiting = await stored_delivery(session_factory, broken)
    errors = []
    for _ in range(3 * 120):
        clock.current += timedelta(seconds=30)
        errors.append(await run_worker(worker))

    assert first == "ValueError"
    assert first_calls == [7_200_101, 7_200_102, 7_200_103]
    assert waiting.status is DeliveryStatus.RETRY_WAIT
    assert waiting.last_error_code == "unexpected_error"
    assert waiting.next_attempt_at == datetime(2030, 1, 1, 12, 5, tzinfo=UTC)
    assert [index for index, error in enumerate(errors) if error] == [9]
    assert [telegram_id for _, telegram_id, _ in gateway.calls[3:]] == [7_200_101]
    failed = await stored_delivery(session_factory, broken)
    assert (failed.status, failed.locked_at) == (DeliveryStatus.FAILED, None)
    async with session_factory() as session:
        broadcast = await session.get(Broadcast, broadcast_id)
    assert broadcast is not None and broadcast.status is BroadcastStatus.COMPLETED
    assert (broadcast.sent_count, broadcast.failed_count) == (2, 1)
    ((_, report),) = gateway.reports
    assert "Доставлено: 2" in report and "; ошибок: 1;" in report


@pytest.mark.asyncio
async def test_broadcast_continues_from_the_unsent_part_after_an_unexpected_error(
    broadcast_database: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    _, session_factory = broadcast_database
    user_id = await add_user(session_factory, 7_200_111, Locale.RU)
    clock = FrozenClock(datetime(2030, 1, 1, 12, tzinfo=UTC))
    await confirmed_broadcast(session_factory, clock, "A" * 4000 + "B" * 4000 + "C")
    transient = TelegramSendError("network", transient=True)
    # A known Telegram error in between starts the count of unexpected ones again.
    gateway = ScriptedGateway(7_200_111, None, UNDECODABLE, transient, UNDECODABLE)
    worker = BroadcastWorker(
        session_factory, cast(BroadcastGateway, gateway), clock=cast(Clock, clock)
    )

    results = []
    for _ in range(4):
        results.append(await run_worker(worker))
        clock.current += timedelta(minutes=5)

    assert results == ["ValueError", None, "ValueError", None]
    assert [value[0] for _, _, value in gateway.calls] == ["A", "B", "B", "B", "B", "C"]
    delivery = await stored_delivery(session_factory, user_id)
    assert (delivery.status, delivery.last_error_code) == (DeliveryStatus.SENT, None)


@pytest.mark.asyncio
async def test_broadcast_delivery_keeps_its_lease_when_the_error_cannot_be_stored(
    broadcast_database: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    _, session_factory = broadcast_database
    user_id = await add_user(session_factory, 7_200_121, Locale.RU)
    clock = FrozenClock(datetime(2030, 1, 1, 12, tzinfo=UTC))
    await confirmed_broadcast(session_factory, clock, "Hello")
    database_down = False

    def unreliable_factory() -> AsyncSession:
        if database_down:
            raise OSError("connection refused")
        return session_factory()

    class Gateway(FakeGateway):
        async def _send(self, kind: str, telegram_id: int, value: str) -> int:
            nonlocal database_down
            database_down = True
            raise UNDECODABLE

    worker = BroadcastWorker(
        cast("async_sessionmaker[AsyncSession]", unreliable_factory),
        cast(BroadcastGateway, Gateway()),
        clock=cast(Clock, clock),
    )

    with pytest.raises(ValueError, match="undecodable"):
        await worker.run_batch()

    delivery = await stored_delivery(session_factory, user_id)
    assert (delivery.status, delivery.last_error_code) == (DeliveryStatus.PROCESSING, None)
    clock.current += timedelta(minutes=5)
    gateway = FakeGateway()
    result = await BroadcastWorker(
        session_factory, cast(BroadcastGateway, gateway), clock=cast(Clock, clock)
    ).run_batch()
    assert result.sent == 1


@pytest.mark.asyncio
async def test_draft_takes_messages_only_in_the_chat_where_it_was_started(
    broadcast_database: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    _, session_factory = broadcast_database
    admin = 7_200_050
    await add_user(session_factory, admin, Locale.RU)
    await add_user(session_factory, admin + 1, Locale.RU)
    service = BroadcastService(session_factory)

    first = await service.create_draft(admin, BroadcastAudience.RU, chat_id=ADMIN_CHAT)

    in_group = await service.pending_draft(admin, ADMIN_CHAT)
    assert in_group is not None and in_group.broadcast_id == first.broadcast_id
    assert await service.pending_draft(admin, admin) is None
    assert await service.pending_draft(admin + 1, ADMIN_CHAT) is None

    second = await service.create_draft(admin, BroadcastAudience.RU, chat_id=admin)

    in_private = await service.pending_draft(admin, admin)
    assert in_private is not None and in_private.broadcast_id == second.broadcast_id
    assert await service.pending_draft(admin, ADMIN_CHAT) is None


@pytest.mark.asyncio
async def test_draft_without_a_chat_is_only_reachable_by_buttons_and_cancel(
    broadcast_database: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    """Such a draft was started by a version that did not store the chat."""
    _, session_factory = broadcast_database
    admin = 7_200_052
    await add_user(session_factory, admin, Locale.RU)
    async with session_factory() as session, session.begin():
        session.add(Broadcast(created_by_telegram_id=admin, audience=BroadcastAudience.RU))
    service = BroadcastService(session_factory)

    active = await service.active_draft(admin)

    assert active is not None
    assert await service.pending_draft(admin, admin) is None
    await service.cancel(active.broadcast_id)
    assert await service.active_draft(admin) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("finish", ["confirm", "cancel"])
async def test_finished_draft_leaves_no_input_mode(
    broadcast_database: tuple[AsyncEngine, async_sessionmaker[AsyncSession]], finish: str
) -> None:
    _, session_factory = broadcast_database
    admin = 7_200_053
    await add_user(session_factory, admin, Locale.RU)
    service = BroadcastService(session_factory)
    draft = await service.create_draft(admin, BroadcastAudience.RU, chat_id=admin)
    await service.set_body(draft.broadcast_id, Locale.RU, "Text")

    await getattr(service, finish)(draft.broadcast_id)

    assert await service.pending_draft(admin, admin) is None
    async with session_factory() as session:
        assert (await session.scalars(select(FsmState))).all() == []
