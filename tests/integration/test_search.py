from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from itertools import count
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select, text
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from terricon_events_bot.application.catalog import CatalogQuery, CatalogStateStore
from terricon_events_bot.application.search import SearchInput
from terricon_events_bot.domain.catalog import (
    CatalogFilter,
    CatalogScope,
    CatalogSection,
    CatalogState,
)
from terricon_events_bot.domain.enums import CategorySlug, EventState, Locale, SourceTheme
from terricon_events_bot.infrastructure.database import create_engine, create_session_factory
from terricon_events_bot.infrastructure.models import Event, EventLocalization, User

pytestmark = pytest.mark.postgres

NOW = datetime(2030, 1, 10, 7, tzinfo=UTC)
ALMATY = ZoneInfo("Asia/Almaty")
SOURCE_IDS = count(1)
Sessions = async_sessionmaker[AsyncSession]


@pytest.fixture
async def sessions(migrated_database_url: str) -> AsyncIterator[Sessions]:
    engine = create_engine(migrated_database_url)
    async with engine.begin() as connection:
        await connection.execute(text("TRUNCATE TABLE users, events RESTART IDENTITY CASCADE"))
    try:
        yield create_session_factory(engine)
    finally:
        await engine.dispose()


async def add_event(
    sessions: Sessions,
    title: str,
    *,
    days: int = 1,
    description: str | None = None,
    speaker: str | None = None,
    title_kz: str | None = None,
    event_type: str | None = None,
    hidden_at: datetime | None = None,
) -> int:
    async with sessions() as session:
        async with session.begin():
            event = Event(
                source_id=next(SOURCE_IDS),
                source_theme=SourceTheme.IT,
                starts_at=NOW + timedelta(days=days),
                event_type=event_type,
                is_available=hidden_at is None,
                state=EventState.ACTIVE if hidden_at is None else EventState.HIDDEN,
                hidden_at=hidden_at,
            )
            session.add(event)
            await session.flush()
            for locale, value in ((Locale.RU, title), (Locale.KZ, title_kz)):
                if value is not None:
                    session.add(
                        EventLocalization(
                            event_id=event.id,
                            locale=locale,
                            title=value,
                            description=description if locale is Locale.RU else None,
                            speaker=speaker if locale is Locale.RU else None,
                            content_hash=value[:64],
                        )
                    )
            return event.id


def catalog(sessions: Sessions, page_size: int = 10) -> CatalogQuery:
    return CatalogQuery(sessions, timezone=ALMATY, page_size=page_size)


async def found(sessions: Sessions, query: str) -> list[str]:
    page = await catalog(sessions).list(CatalogFilter.search(query), Locale.RU, 1, now=NOW)
    assert page.total == len(page.items)
    return [item.title for item in page.items]


@pytest.mark.parametrize(
    "query",
    [
        "маркетинг",
        "МАРКЕТИНГА",
        "маркетинге малый бизнес",
        "отчеты",
        "отчёт",
        "Ахметовой",
        "startup",
        "кездесу",
    ],
)
async def test_search_reads_title_description_and_speaker_in_any_word_form(
    sessions: Sessions, query: str
) -> None:
    await add_event(
        sessions,
        "Маркетинг для малого бизнеса",
        description="Разбираем отчёты и рекламу для startups",
        speaker="Алия Ахметова",
        title_kz="Маркетинг кездесуі: кездесу",
    )
    await add_event(sessions, "Вечер настольных игр")

    assert await found(sessions, query) == ["Маркетинг для малого бизнеса"]


async def test_upcoming_events_come_first_then_the_archive(sessions: Sessions) -> None:
    ids = {days: await add_event(sessions, f"Python {days}", days=days) for days in (-1, 9, -30, 2)}
    await add_event(sessions, "Python cancelled", days=5, hidden_at=NOW)
    await add_event(sessions, "Python cancelled before", days=-3, hidden_at=NOW - timedelta(days=9))
    await add_event(sessions, "Python course", days=20, event_type="course")
    query, filters = catalog(sessions, page_size=2), CatalogFilter.search("python")

    pages = [await query.list(filters, Locale.RU, number, now=NOW) for number in (1, 2, 3)]

    assert [[item.title for item in page.items] for page in pages] == [
        ["Python 2", "Python 9"],
        ["Python course", "Python -1"],
        ["Python -30"],
    ]
    assert await query.adjacent_ids(filters, ids[-1], now=NOW) == (
        pages[1].items[0].id,
        ids[-30],
    )
    assert await query.locate(filters, ids[-30], now=NOW) == 3
    past = await query.get(ids[-1], Locale.RU, now=NOW)
    upcoming = await query.get(ids[2], Locale.RU, now=NOW)
    assert past is not None and past.is_past
    assert upcoming is not None and not upcoming.is_past


@pytest.mark.parametrize(
    "query", ["и в на", "!!! & | ( ) : *", "'; DROP TABLE users; --", '"', "\\", "%", "нет-такого"]
)
async def test_strange_queries_find_nothing_without_an_error(
    sessions: Sessions, query: str
) -> None:
    await add_event(sessions, "Маркетинг в деле и на практике")

    assert await found(sessions, query) == []


async def test_search_can_use_its_index(sessions: Sessions) -> None:
    query = catalog(sessions)
    conditions = query._conditions(CatalogFilter.search("python"), NOW, None)
    async with sessions() as session:
        await session.execute(text("SET LOCAL enable_seqscan = off"))
        statement = select(Event.id).where(*conditions)
        sql = statement.compile(
            dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
        )
        plan = "\n".join(
            (await session.execute(text(f"EXPLAIN {sql}".replace(":", "\\:")))).scalars()
        )

    assert "ix_event_localizations_search" in plan


async def test_search_mode_and_search_list_keep_the_filters_of_events(sessions: Sessions) -> None:
    async with sessions() as session:
        async with session.begin():
            user = User(telegram_id=100)
            session.add(user)
            await session.flush()
            user_id = user.id
    search, store = SearchInput(sessions), CatalogStateStore(sessions)

    assert not await search.is_active(user_id)
    await search.begin(user_id)
    await search.begin(user_id)
    assert await search.is_active(user_id)
    assert await search.finish(user_id)
    assert not await search.finish(user_id)
    assert not await search.is_active(user_id)

    events = CatalogState(
        CatalogFilter(
            CatalogSection.ARCHIVE,
            CatalogFilter.default(CatalogSection.ARCHIVE).period,
            category=CategorySlug.AI_DATA,
        )
    )
    await store.save(user_id, events)
    results = CatalogState(CatalogFilter.search("python"), page=2)
    await store.save(user_id, results)
    assert await store.load(user_id) == results
    assert await store.switch(user_id, CatalogScope.EVENTS) == events
