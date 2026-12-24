from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from terricon_events_bot.application.attendance import AttendanceService
from terricon_events_bot.application.catalog import CatalogQuery, CatalogStateStore
from terricon_events_bot.application.users import UserService
from terricon_events_bot.domain.catalog import (
    CatalogFilter,
    CatalogPeriod,
    CatalogScope,
    CatalogSection,
    CatalogState,
)
from terricon_events_bot.domain.enums import (
    AccessMode,
    CategorySlug,
    EventState,
    Locale,
    SourceTheme,
)
from terricon_events_bot.domain.event_kinds import EventKind
from terricon_events_bot.infrastructure.database import create_engine, create_session_factory
from terricon_events_bot.infrastructure.models import (
    Event,
    EventAttendance,
    EventLocalization,
    FsmState,
    User,
)

pytestmark = pytest.mark.postgres

NOW = datetime(2030, 1, 10, 7, tzinfo=UTC)  # 12:00 Almaty
ALMATY = ZoneInfo("Asia/Almaty")
Sessions = async_sessionmaker[AsyncSession]


class FrozenClock:
    def __init__(self, current: datetime) -> None:
        self.current = current

    def now(self) -> datetime:
        return self.current


@pytest.fixture
async def sessions(migrated_database_url: str) -> AsyncIterator[Sessions]:
    engine = create_engine(migrated_database_url)
    async with engine.begin() as connection:
        await connection.execute(text("TRUNCATE TABLE users, events RESTART IDENTITY CASCADE"))
    try:
        yield create_session_factory(engine)
    finally:
        await engine.dispose()


async def add_user(sessions: Sessions, telegram_id: int = 100) -> int:
    async with sessions() as session:
        async with session.begin():
            user = User(telegram_id=telegram_id, access_granted=True)
            session.add(user)
            await session.flush()
            return user.id


async def add_event(sessions: Sessions, source_id: int, starts_at: datetime, **values: Any) -> int:
    async with sessions() as session:
        async with session.begin():
            event = Event(
                source_id=source_id, source_theme=SourceTheme.IT, starts_at=starts_at, **values
            )
            session.add(event)
            await session.flush()
            session.add(
                EventLocalization(
                    event_id=event.id,
                    locale=Locale.RU,
                    title=f"Event {source_id}",
                    content_hash=str(source_id),
                )
            )
            return event.id


async def test_mark_is_set_and_removed_and_repeated_taps_change_nothing(
    sessions: Sessions,
) -> None:
    user_id = await add_user(sessions)
    event_id = await add_event(sessions, 1, NOW + timedelta(days=1))
    clock = FrozenClock(NOW)
    service = AttendanceService(sessions, clock=clock)

    assert await service.status(user_id, event_id) is False
    await asyncio.gather(*(service.set(user_id, event_id, going=True) for _ in range(3)))
    assert await service.status(user_id, event_id) is True
    clock.current += timedelta(hours=1)
    await service.set(user_id, event_id, going=True)

    async with sessions() as session:
        mark = (await session.scalars(select(EventAttendance))).one()
    assert mark.marked_at == NOW

    await service.set(user_id, event_id, going=False)
    await service.set(user_id, event_id, going=False)
    assert await service.status(user_id, event_id) is False


@pytest.mark.parametrize(
    ("starts_at", "values"),
    [
        (NOW, {}),
        (NOW - timedelta(days=1), {}),
        (NOW + timedelta(days=1), {"event_type": "accelerator"}),
        (NOW + timedelta(days=1), {"is_available": False, "state": EventState.HIDDEN}),
    ],
)
async def test_only_a_meeting_that_is_still_to_come_can_be_marked(
    sessions: Sessions, starts_at: datetime, values: dict[str, Any]
) -> None:
    user_id = await add_user(sessions)
    event_id = await add_event(sessions, 1, starts_at, **values)
    service = AttendanceService(sessions, clock=FrozenClock(NOW))

    await service.set(user_id, event_id, going=True)

    assert await service.status(user_id, event_id) is None
    assert await service.status(user_id, 999) is None
    async with sessions() as session:
        assert await session.scalar(select(func.count()).select_from(EventAttendance)) == 0


async def test_my_events_are_the_marked_upcoming_ones_by_date(sessions: Sessions) -> None:
    user_id, other_id = await add_user(sessions), await add_user(sessions, 200)
    later = await add_event(sessions, 1, NOW + timedelta(days=9))
    sooner = await add_event(sessions, 2, NOW + timedelta(days=2))
    middle = await add_event(sessions, 3, NOW + timedelta(days=5))
    unmarked = await add_event(sessions, 4, NOW + timedelta(days=3))
    cancelled = await add_event(sessions, 5, NOW + timedelta(days=4))
    past = await add_event(sessions, 6, NOW + timedelta(days=1))
    service = AttendanceService(sessions, clock=FrozenClock(NOW))
    for event_id in (later, sooner, middle, cancelled, past):
        await service.set(user_id, event_id, going=True)
    await service.set(other_id, unmarked, going=True)
    async with sessions() as session:
        async with session.begin():
            await session.execute(
                update(Event)
                .where(Event.id == cancelled)
                .values(is_available=False, state=EventState.HIDDEN)
            )
            await session.execute(
                update(Event).where(Event.id == past).values(starts_at=NOW - timedelta(days=1))
            )
    query = CatalogQuery(sessions, timezone=ALMATY, page_size=2)
    mine = CatalogFilter.default(CatalogSection.UPCOMING, CatalogScope.ATTENDING)

    first = await query.list(mine, Locale.RU, 1, user_id=user_id, now=NOW)
    second = await query.list(mine, Locale.RU, 2, user_id=user_id, now=NOW)

    assert [item.id for item in first.items] == [sooner, middle]
    assert [item.id for item in second.items] == [later]
    assert (first.pages, first.total) == (2, 3)
    assert await query.adjacent_ids(mine, middle, user_id=user_id, now=NOW) == (sooner, later)
    assert await query.locate(mine, later, user_id=user_id, now=NOW) == 2
    assert await query.locate(mine, unmarked, user_id=user_id, now=NOW) is None
    with pytest.raises(ValueError, match="user"):
        await query.list(mine, Locale.RU, 1, now=NOW)


async def test_deleting_the_profile_deletes_the_marks(sessions: Sessions) -> None:
    user_id = await add_user(sessions)
    event_id = await add_event(sessions, 1, NOW + timedelta(days=1))
    await AttendanceService(sessions, clock=FrozenClock(NOW)).set(user_id, event_id, going=True)
    users = UserService(
        sessions,
        access_mode=AccessMode.ALLOWLIST,
        allowed_telegram_ids=frozenset((100,)),
        admin_telegram_ids=frozenset(),
    )

    await users.delete_profile(user_id)

    async with sessions() as session:
        assert await session.scalar(select(func.count()).select_from(EventAttendance)) == 0


EVENTS_STATE = CatalogState(
    CatalogFilter(CatalogSection.ARCHIVE, CatalogPeriod.MONTHS_3, category=CategorySlug.AI_DATA)
)
PROGRAMS_STATE = CatalogState(
    CatalogFilter(
        CatalogSection.ARCHIVE,
        CatalogPeriod.ALL,
        scope=CatalogScope.PROGRAMS,
        program_kind=EventKind.COURSE,
    )
)


async def test_filters_of_events_and_programs_survive_a_visit_to_my_events(
    sessions: Sessions,
) -> None:
    user_id = await add_user(sessions)
    store = CatalogStateStore(sessions)
    await store.save(user_id, EVENTS_STATE)
    await store.switch(user_id, CatalogScope.PROGRAMS)
    await store.save(user_id, PROGRAMS_STATE)

    mine = await store.switch(user_id, CatalogScope.ATTENDING)
    assert mine.filters.scope is CatalogScope.ATTENDING
    await store.save(user_id, mine)
    assert await store.load(user_id) == mine

    assert await store.switch(user_id, CatalogScope.EVENTS) == EVENTS_STATE
    assert await store.switch(user_id, CatalogScope.PROGRAMS) == PROGRAMS_STATE


async def test_filters_parked_by_the_previous_version_are_restored(sessions: Sessions) -> None:
    user_id = await add_user(sessions)
    async with sessions() as session:
        async with session.begin():
            session.add(
                FsmState(
                    user_id=user_id,
                    scope="catalog",
                    state="filters",
                    data={**PROGRAMS_STATE.to_data(), "parked": EVENTS_STATE.to_data()},
                )
            )
    store = CatalogStateStore(sessions)

    await store.switch(user_id, CatalogScope.ATTENDING)

    assert await store.switch(user_id, CatalogScope.EVENTS) == EVENTS_STATE
    assert await store.switch(user_id, CatalogScope.PROGRAMS) == PROGRAMS_STATE
