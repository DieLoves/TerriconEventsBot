from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from decimal import Decimal

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from terricon_events_bot.application.admin import AdminService, MissingConfirmation
from terricon_events_bot.application.sync import missing_code
from terricon_events_bot.domain.enums import (
    AIOperation,
    ClassificationStatus,
    Locale,
    SourceTheme,
    SyncEndpointStatus,
)
from terricon_events_bot.infrastructure.database import create_engine, create_session_factory
from terricon_events_bot.infrastructure.models import (
    AIUsage,
    Event,
    EventClassification,
    SyncEndpointState,
    SyncState,
    User,
)

pytestmark = pytest.mark.postgres


@pytest.fixture
async def admin_database(
    migrated_database_url: str,
) -> AsyncIterator[tuple[AsyncEngine, async_sessionmaker[AsyncSession]]]:
    engine = create_engine(migrated_database_url)
    async with engine.begin() as connection:
        await connection.execute(text("TRUNCATE TABLE users, events RESTART IDENTITY CASCADE"))
        await connection.execute(text("TRUNCATE TABLE openai_usage RESTART IDENTITY CASCADE"))
        await connection.execute(text("TRUNCATE TABLE sync_endpoint_states"))
    try:
        yield engine, create_session_factory(engine)
    finally:
        async with engine.begin() as connection:
            await connection.execute(
                text("TRUNCATE TABLE users, events, openai_usage RESTART IDENTITY CASCADE")
            )
            await connection.execute(text("TRUNCATE TABLE sync_endpoint_states"))
        await engine.dispose()


@pytest.mark.asyncio
async def test_admin_stats_and_manual_reclassification_reset_queue_state(
    admin_database: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    _, session_factory = admin_database
    now = datetime.now(UTC)
    async with session_factory() as session:
        async with session.begin():
            session.add_all(
                [
                    User(
                        telegram_id=7_300_001,
                        locale=Locale.RU,
                        is_active=True,
                        access_granted=True,
                    ),
                    User(
                        telegram_id=7_300_002,
                        locale=Locale.KZ,
                        is_active=False,
                        access_granted=True,
                    ),
                ]
            )
            event = Event(
                source_id=7_300_100,
                source_theme=SourceTheme.IT,
                starts_at=now,
                semantic_hash="a" * 64,
                revision=3,
            )
            session.add(event)
            await session.flush()
            session.add(
                EventClassification(
                    event_id=event.id,
                    status=ClassificationStatus.COMPLETED,
                    semantic_hash="b" * 64,
                    model="old-model",
                    prompt_version="old",
                    attempts=2,
                    input_tokens=10,
                    output_tokens=5,
                    cost_usd=Decimal("0.5"),
                    result_metadata={},
                )
            )
            session.add(
                AIUsage(
                    event_id=event.id,
                    operation=AIOperation.CLASSIFICATION,
                    model="model",
                    input_tokens=10,
                    output_tokens=5,
                    cost_usd=Decimal("1.25"),
                    occurred_at=now,
                )
            )
            event_id = event.id
    service = AdminService(session_factory)

    stats = await service.stats()
    await service.reclassify(event_id)

    async with session_factory() as session:
        classification = await session.get(EventClassification, event_id)
    assert stats.users == 2
    assert stats.active_users == 1
    assert stats.events == 1
    assert stats.ai_cost_usd == Decimal("1.250000000")
    assert classification is not None
    assert classification.status is ClassificationStatus.PENDING
    assert classification.semantic_hash == "a" * 64
    assert classification.attempts == 0
    assert classification.result_metadata["manual_reclassify"] is True
    assert classification.result_metadata["notify_new"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("metadata", "expected"),
    [({"notify_new": True}, True), ({"notify_new": False}, False), (None, False)],
)
async def test_reclassify_keeps_a_pending_new_event_announcement(
    admin_database: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    metadata: dict[str, object] | None,
    expected: bool,
) -> None:
    _, session_factory = admin_database
    async with session_factory() as session:
        async with session.begin():
            event = Event(
                source_id=7_300_200,
                source_theme=SourceTheme.IT,
                starts_at=datetime.now(UTC),
                semantic_hash="a" * 64,
                revision=1,
            )
            session.add(event)
            await session.flush()
            event_id = event.id
            if metadata is not None:
                session.add(
                    EventClassification(
                        event_id=event_id,
                        status=ClassificationStatus.RETRY_WAIT,
                        semantic_hash="a" * 64,
                        result_metadata=metadata,
                    )
                )

    await AdminService(session_factory).reclassify(event_id)

    async with session_factory() as session:
        classification = await session.get(EventClassification, event_id)
    assert classification is not None
    assert classification.result_metadata["notify_new"] is expected


@pytest.mark.asyncio
async def test_admin_status_exposes_each_sync_endpoint(
    admin_database: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    _, session_factory = admin_database
    now = datetime.now(UTC)
    async with session_factory() as session:
        async with session.begin():
            session.add_all(
                [
                    SyncEndpointState(
                        locale=Locale.RU,
                        source_theme=SourceTheme.IT,
                        last_status=SyncEndpointStatus.SUCCEEDED,
                        last_success_at=now,
                    ),
                    SyncEndpointState(
                        locale=Locale.KZ,
                        source_theme=SourceTheme.BUSINESS,
                        last_status=SyncEndpointStatus.FAILED,
                        consecutive_failures=2,
                        last_error_code="timeout",
                    ),
                ]
            )

    status = await AdminService(session_factory).status()

    assert status.endpoint_failures == 1
    assert len(status.endpoints) == 2
    failed = next(endpoint for endpoint in status.endpoints if endpoint.last_error_code)
    assert failed.locale is Locale.KZ
    assert failed.source_theme is SourceTheme.BUSINESS
    assert failed.consecutive_failures == 2


@pytest.mark.asyncio
async def test_confirm_missing_moves_the_suspected_events_once(
    admin_database: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    _, session_factory = admin_database
    service = AdminService(session_factory)
    code = missing_code([10, 20, 30])

    assert await service.confirm_missing(code) == MissingConfirmation(0, None, confirmed=False)

    async with session_factory() as session:
        async with session.begin():
            # The migrated database already has the singleton row.
            await session.merge(
                SyncState(id=1, suspected_missing_ids=[30, 20, 10], confirmed_missing_ids=[40, 20])
            )

    status = await service.status()
    assert (status.suspected_missing, status.missing_code) == (3, code)
    for expected in (None, "3", missing_code([10, 20, 31])):
        assert await service.confirm_missing(expected) == MissingConfirmation(
            3, code, confirmed=False
        )
    assert await service.confirm_missing(code) == MissingConfirmation(3, code, confirmed=True)
    assert await service.confirm_missing(code) == MissingConfirmation(0, None, confirmed=False)

    async with session_factory() as session:
        async with session.begin():
            state = await session.get(SyncState, 1)
            assert state is not None
            moved = (state.suspected_missing_ids, state.confirmed_missing_ids)
            state.confirmed_missing_ids = []
    assert moved == ([], [10, 20, 30, 40])


@pytest.mark.asyncio
async def test_confirm_missing_waits_for_a_running_sync_and_sees_its_set(
    admin_database: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    _, session_factory = admin_database
    grown = list(range(1, 21))
    async with session_factory() as session:
        async with session.begin():
            await session.merge(
                SyncState(id=1, suspected_missing_ids=grown[:5], confirmed_missing_ids=[])
            )

    async def wait_until_blocked() -> None:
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

    async with session_factory() as sync_session:
        async with sync_session.begin():
            state = await sync_session.get(SyncState, 1, with_for_update=True)
            assert state is not None
            state.suspected_missing_ids = grown
            await sync_session.flush()
            confirmation = asyncio.create_task(
                AdminService(session_factory).confirm_missing(missing_code(grown[:5]))
            )
            await asyncio.wait_for(wait_until_blocked(), timeout=10)
    result = await asyncio.wait_for(confirmation, timeout=10)

    async with session_factory() as session:
        async with session.begin():
            state = await session.get(SyncState, 1)
            assert state is not None
            stored = (state.suspected_missing_ids, state.confirmed_missing_ids)
            state.suspected_missing_ids = []
            state.confirmed_missing_ids = []
    assert stored == (grown, [])
    assert result == MissingConfirmation(20, missing_code(grown), confirmed=False)
