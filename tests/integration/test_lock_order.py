"""Synchronization, classification and admin commands share ``events`` and
``event_classifications`` rows and must not deadlock.

One transaction is stopped at a chosen SQL statement, the other one runs until PostgreSQL
reports it as waiting or it finishes, and only then the first one continues.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Coroutine
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import delete, func, select, text
from sqlalchemy import event as sqlalchemy_event
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine
from sqlalchemy.util import await_only

from terricon_events_bot.application.admin import AdminService
from terricon_events_bot.application.classification import (
    AIPricing,
    ClassificationWorker,
)
from terricon_events_bot.application.sync import SyncResult, SyncService
from terricon_events_bot.domain.ai import (
    AIAdapterError,
    AIUsageData,
    ClassificationInput,
    ClassificationOutput,
    ClassificationResult,
    TranslationInput,
    TranslationOutput,
    TranslationResult,
)
from terricon_events_bot.domain.enums import (
    CategorySlug,
    ClassificationStatus,
    EventFormat,
    Locale,
    SourceTheme,
    SyncRunStatus,
    SyncTrigger,
    TranslationSource,
)
from terricon_events_bot.domain.events import SourceEvent, SourceEventLocalization
from terricon_events_bot.infrastructure.database import (
    create_session_factory,
    normalize_async_database_url,
)
from terricon_events_bot.infrastructure.models import (
    AIUsage,
    Event,
    EventCategory,
    EventClassification,
    EventLocalization,
)
from terricon_events_bot.infrastructure.terricon.client import EndpointPayload

pytestmark = pytest.mark.postgres

NOW = datetime(2030, 1, 10, 12, tzinfo=UTC)
USAGE = AIUsageData(input_tokens=120, output_tokens=8)


class StageSource:
    def __init__(self) -> None:
        self.titles: dict[Locale, str] = {}
        self.link: str | None = None

    async def fetch_stage(self, locale: Locale) -> EndpointPayload:
        title = self.titles.get(locale)
        events = () if title is None else (source_event(locale, title, self.link),)
        return EndpointPayload(
            events=events,
            observed_source_ids=frozenset(item.source_id for item in events),
            invalid_records=0,
            attempts=1,
        )

    async def fetch_detailed(self, locale: Locale, theme: SourceTheme) -> EndpointPayload:
        raise AssertionError("The primary source never fails here")


class FakeAI:
    def __init__(self, error: AIAdapterError | None = None) -> None:
        self.error = error

    async def classify_event(self, value: ClassificationInput) -> ClassificationResult:
        if self.error is not None:
            raise self.error
        return ClassificationResult(
            output=ClassificationOutput(categories=(CategorySlug.AI_DATA,)),
            usage=USAGE,
            model="model",
            prompt_version="classification-v1",
            duration_ms=1,
        )

    async def translate_missing_locale(self, value: TranslationInput) -> TranslationResult:
        return TranslationResult(
            output=TranslationOutput(
                title="machine", description=None, audience=None, speaker=None
            ),
            usage=USAGE,
            model="model",
            prompt_version="translation-v1",
            duration_ms=1,
        )


class PausedStatement:
    """Stops the engine once, right before a statement with one of the fragments.

    It is the first such statement after ``skip`` others.
    """

    def __init__(self, engine: AsyncEngine, *fragments: str, skip: int = 0) -> None:
        self._fragments = fragments
        self._skip = skip
        self.reached = asyncio.Event()
        self.resume = asyncio.Event()
        sqlalchemy_event.listen(engine.sync_engine, "before_cursor_execute", self._before)

    def _before(self, _connection: Any, _cursor: Any, statement: str, *_: Any) -> None:
        if not self.reached.is_set() and any(part in statement for part in self._fragments):
            if self._skip:
                self._skip -= 1
                return
            self.reached.set()
            await_only(self.resume.wait())


@pytest.fixture
async def engines(migrated_database_url: str) -> AsyncIterator[tuple[AsyncEngine, AsyncEngine]]:
    """Two engines, so that a pause in one never stops the other.

    The timeouts exceed deadlock_timeout (1 s): a deadlock is reported as such, and any
    other endless wait still fails quickly.
    """
    url = normalize_async_database_url(migrated_database_url)
    settings = {"lock_timeout": "5s", "statement_timeout": "8s"}
    first, second = (
        create_async_engine(url, connect_args={"server_settings": settings}) for _ in range(2)
    )
    truncate = text(
        "TRUNCATE TABLE sync_state, sync_runs, sync_endpoint_states, events, admin_alerts, "
        "openai_usage RESTART IDENTITY CASCADE"
    )
    async with first.begin() as connection:
        await connection.execute(truncate)
    try:
        yield first, second
    finally:
        async with first.begin() as connection:
            await connection.execute(truncate)
        await first.dispose()
        await second.dispose()


def source_event(locale: Locale, title: str, link: str | None) -> SourceEvent:
    return SourceEvent(
        source_id=101,
        source_theme=SourceTheme.IT,
        starts_at=NOW + timedelta(days=5),
        event_format=EventFormat.OFFLINE,
        event_languages=("ru",),
        address=None,
        registration_url=None,
        recording_url=None,
        poster_url=None,
        localization=SourceEventLocalization(
            locale=locale,
            title=title,
            description=None,
            audience=None,
            speaker=None,
            details_url=link,
            content_hash=f"{title}{link or ''}".encode().hex().ljust(64, "0")[-64:],
        ),
    )


def sync_service(engine: AsyncEngine, source: StageSource) -> SyncService:
    return SyncService(create_session_factory(engine), source, clock=lambda: NOW)


def classification_worker(engine: AsyncEngine, ai: FakeAI) -> ClassificationWorker:
    return ClassificationWorker(
        create_session_factory(engine),
        ai,
        model="model",
        monthly_budget_usd=Decimal("5"),
        pricing=AIPricing(Decimal("0.20"), Decimal("1.20")),
        clock=lambda: NOW + timedelta(minutes=1),
    )


async def seed(engine: AsyncEngine, titles: dict[Locale, str]) -> StageSource:
    source = StageSource()
    source.titles = titles
    await sync_service(engine, source).run(SyncTrigger.STARTUP)
    return source


async def overlap[First, Second](
    pause: PausedStatement,
    first: Coroutine[Any, Any, First],
    second: Coroutine[Any, Any, Second],
    observer: AsyncEngine,
) -> tuple[First, Second]:
    """Run ``second`` while ``first`` is paused; resume once ``second`` waits or is done."""
    async with asyncio.timeout(20), asyncio.TaskGroup() as group:
        first_task = group.create_task(first)
        await pause.reached.wait()
        second_task = group.create_task(second)
        while not second_task.done() and not await has_lock_wait(observer):  # noqa: ASYNC110
            await asyncio.sleep(0.01)
        pause.resume.set()
    return first_task.result(), second_task.result()


async def has_lock_wait(engine: AsyncEngine) -> bool:
    async with engine.connect() as connection:
        return bool(
            await connection.scalar(
                text(
                    "SELECT count(*) FROM pg_locks JOIN pg_stat_activity USING (pid) "
                    "WHERE NOT granted AND datname = current_database()"
                )
            )
        )


async def stored_classification(
    factory: async_sessionmaker[Any],
) -> tuple[Event, EventClassification]:
    async with factory() as session:
        event = (await session.scalars(select(Event))).one()
        classification = await session.get(EventClassification, event.id)
        assert classification is not None
        return event, classification


@pytest.mark.parametrize(
    "error",
    [
        None,
        AIAdapterError("invalid_response", usage=USAGE),
        AIAdapterError("timeout"),
    ],
    ids=["success", "paid-failure", "free-failure"],
)
async def test_sync_requeues_an_event_whose_classification_is_being_saved(
    engines: tuple[AsyncEngine, AsyncEngine], error: AIAdapterError | None
) -> None:
    sync_engine, worker_engine = engines
    source = await seed(sync_engine, {Locale.RU: "old", Locale.KZ: "old kz"})
    source.titles = {Locale.RU: "new", Locale.KZ: "new kz"}
    # The worker already holds its event_classifications row here.
    pause = PausedStatement(
        worker_engine, "INSERT INTO openai_usage", "INSERT INTO event_categories"
    )

    batch, synced = await overlap(
        pause,
        classification_worker(worker_engine, FakeAI(error)).run_batch(limit=1),
        sync_service(sync_engine, source).run(SyncTrigger.SCHEDULED),
        sync_engine,
    )

    assert batch.claimed == 1 and batch.stale == 0
    assert synced.status is SyncRunStatus.SUCCEEDED and synced.updated_events == 1
    event, classification = await stored_classification(create_session_factory(sync_engine))
    # The result for the old text must not pass for a classification of the new one.
    assert classification.semantic_hash == event.semantic_hash
    assert classification.status is ClassificationStatus.PENDING
    assert classification.attempts == 0


async def test_sync_brings_the_official_locale_while_its_translation_is_being_saved(
    engines: tuple[AsyncEngine, AsyncEngine],
) -> None:
    sync_engine, worker_engine = engines
    source = await seed(sync_engine, {Locale.RU: "title"})
    source.titles = {Locale.RU: "title", Locale.KZ: "official"}
    pause = PausedStatement(worker_engine, "INSERT INTO event_localizations")

    _, synced = await overlap(
        pause,
        classification_worker(worker_engine, FakeAI()).run_batch(limit=1),
        sync_service(sync_engine, source).run(SyncTrigger.SCHEDULED),
        sync_engine,
    )

    assert synced.status is SyncRunStatus.SUCCEEDED
    factory = create_session_factory(sync_engine)
    event, classification = await stored_classification(factory)
    async with factory() as session:
        translated = await session.get(EventLocalization, (event.id, Locale.KZ))
    assert translated is not None
    assert translated.title == "official"
    assert translated.translation_source is TranslationSource.OFFICIAL
    assert classification.status is ClassificationStatus.PENDING


async def test_translation_saved_right_after_a_sync_takes_the_new_link(
    engines: tuple[AsyncEngine, AsyncEngine],
) -> None:
    sync_engine, worker_engine = engines
    source = await seed(sync_engine, {Locale.RU: "title"})
    source.link = "https://terricon.example/new"
    # The first usage row belongs to the classification, the second to the translation.
    pause = PausedStatement(worker_engine, "INSERT INTO openai_usage", skip=1)

    _, synced = await overlap(
        pause,
        classification_worker(worker_engine, FakeAI()).run_batch(limit=1),
        sync_service(sync_engine, source).run(SyncTrigger.SCHEDULED),
        sync_engine,
    )

    assert synced.status is SyncRunStatus.SUCCEEDED and synced.updated_events == 1
    factory = create_session_factory(sync_engine)
    event, _ = await stored_classification(factory)
    async with factory() as session:
        translated = await session.get(EventLocalization, (event.id, Locale.KZ))
    assert translated is not None
    assert translated.translation_source is TranslationSource.MACHINE
    assert translated.details_url == "https://terricon.example/new"


async def test_manual_reclassify_while_the_classification_is_being_saved(
    engines: tuple[AsyncEngine, AsyncEngine],
) -> None:
    admin_engine, worker_engine = engines
    await seed(admin_engine, {Locale.RU: "title", Locale.KZ: "title kz"})
    factory = create_session_factory(admin_engine)
    event, _ = await stored_classification(factory)
    pause = PausedStatement(worker_engine, "INSERT INTO openai_usage")

    batch, _ = await overlap(
        pause,
        classification_worker(worker_engine, FakeAI()).run_batch(limit=1),
        AdminService(factory).reclassify(event.id),
        admin_engine,
    )

    assert batch.completed == 1
    _, classification = await stored_classification(factory)
    assert classification.status is ClassificationStatus.PENDING
    assert classification.result_metadata["manual_reclassify"] is True


async def test_classification_waits_for_a_sync_that_requeues_the_event(
    engines: tuple[AsyncEngine, AsyncEngine],
) -> None:
    sync_engine, worker_engine = engines
    source = await seed(sync_engine, {Locale.RU: "old", Locale.KZ: "old kz"})
    source.titles = {Locale.RU: "new", Locale.KZ: "new kz"}
    # The sync has read the texts and holds the event_classifications row here.
    sync_pause = PausedStatement(sync_engine, "UPDATE event_classifications")
    waited = False

    class SyncDuringTheCall(FakeAI):
        """The sync reaches its pause between the claim and the saving of the result."""

        async def classify_event(self, value: ClassificationInput) -> ClassificationResult:
            nonlocal sync_task
            sync_task = group.create_task(
                sync_service(sync_engine, source).run(SyncTrigger.SCHEDULED)
            )
            await sync_pause.reached.wait()
            return await super().classify_event(value)

    sync_task: asyncio.Task[SyncResult] | None = None
    observer = create_async_engine(worker_engine.url)
    try:
        async with asyncio.timeout(20), asyncio.TaskGroup() as group:
            worker_task = group.create_task(
                classification_worker(worker_engine, SyncDuringTheCall()).run_batch(limit=1)
            )
            while not worker_task.done() and not waited:
                waited = await has_lock_wait(observer)
                await asyncio.sleep(0.01)
            sync_pause.resume.set()
    finally:
        await observer.dispose()

    assert waited
    assert sync_task is not None and sync_task.result().updated_events == 1
    batch = worker_task.result()
    assert batch.claimed == batch.stale == 1
    event, classification = await stored_classification(create_session_factory(sync_engine))
    assert classification.semantic_hash == event.semantic_hash
    assert classification.status is ClassificationStatus.PENDING


async def test_reclassify_does_not_block_rows_that_reference_the_event(
    engines: tuple[AsyncEngine, AsyncEngine],
) -> None:
    admin_engine, other_engine = engines
    await seed(admin_engine, {Locale.RU: "title", Locale.KZ: "title kz"})
    factory = create_session_factory(admin_engine)
    event, _ = await stored_classification(factory)
    # The command holds the event here and has not reached event_classifications yet.
    pause = PausedStatement(admin_engine, "FROM event_classifications")

    async with asyncio.timeout(20), asyncio.TaskGroup() as group:
        command = group.create_task(AdminService(factory).reclassify(event.id))
        await pause.reached.wait()
        # Fails with lock_timeout if the foreign key check has to wait for the command.
        async with create_session_factory(other_engine)() as session, session.begin():
            session.add(EventCategory(event_id=event.id, category=CategorySlug.OTHER))
        pause.resume.set()

    assert command.exception() is None


async def test_event_deletion_while_the_classification_is_being_saved(
    engines: tuple[AsyncEngine, AsyncEngine],
) -> None:
    """The bot never deletes events, but manual SQL may: the delete cascades to the queue."""
    admin_engine, worker_engine = engines
    await seed(admin_engine, {Locale.RU: "title", Locale.KZ: "title kz"})
    pause = PausedStatement(worker_engine, "INSERT INTO openai_usage")

    async def delete_events() -> None:
        async with admin_engine.begin() as connection:
            await connection.execute(delete(Event))

    batch, _ = await overlap(
        pause,
        classification_worker(worker_engine, FakeAI()).run_batch(limit=1),
        delete_events(),
        admin_engine,
    )

    assert batch.completed == 1
    async with create_session_factory(admin_engine)() as session:
        assert await session.scalar(select(func.count()).select_from(EventClassification)) == 0
        # The money spent stays in the ledger.
        assert (await session.scalars(select(AIUsage.event_id))).all() == [None]


async def test_event_rows_locked_by_sync_do_not_block_rows_that_reference_them(
    engines: tuple[AsyncEngine, AsyncEngine],
) -> None:
    sync_engine, worker_engine = engines
    source = await seed(sync_engine, {Locale.RU: "title", Locale.KZ: "title kz"})
    # The sync holds its events here and has not reached event_classifications yet.
    pause = PausedStatement(sync_engine, "FROM event_classifications")

    async with asyncio.timeout(20), asyncio.TaskGroup() as group:
        sync_task = group.create_task(sync_service(sync_engine, source).run(SyncTrigger.SCHEDULED))
        await pause.reached.wait()
        # Fails with lock_timeout if the worker needs anything the paused sync holds.
        batch = await classification_worker(worker_engine, FakeAI()).run_batch(limit=1)
        pause.resume.set()

    assert sync_task.result().status is SyncRunStatus.SUCCEEDED
    assert batch.completed == 1
    factory = create_session_factory(sync_engine)
    _, classification = await stored_classification(factory)
    assert classification.status is ClassificationStatus.COMPLETED
    async with factory() as session:
        categories = (await session.scalars(select(EventCategory.category))).all()
    assert categories == [CategorySlug.AI_DATA]
