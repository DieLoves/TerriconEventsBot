from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

import pytest
from alembic import command
from sqlalchemy import inspect, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from terricon_events_bot.domain.enums import EventFormat, EventState, SourceTheme
from terricon_events_bot.infrastructure import models
from terricon_events_bot.infrastructure.database import Base
from terricon_events_bot.infrastructure.models import Event

_ = models

pytestmark = pytest.mark.postgres


@pytest.mark.asyncio
async def test_migrations_create_all_tables_and_critical_indexes(
    migrated_database_url: str,
) -> None:
    engine = create_async_engine(migrated_database_url)
    try:
        async with engine.connect() as connection:
            tables = await connection.run_sync(lambda sync: set(inspect(sync).get_table_names()))
            event_indexes = await connection.run_sync(
                lambda sync: {item["name"] for item in inspect(sync).get_indexes("events")}
            )
            outbox_indexes = await connection.run_sync(
                lambda sync: {
                    item["name"] for item in inspect(sync).get_indexes("notification_outbox")
                }
            )
            change_indexes = await connection.run_sync(
                lambda sync: {item["name"] for item in inspect(sync).get_indexes("domain_changes")}
            )
            broadcast_delivery_indexes = await connection.run_sync(
                lambda sync: {
                    item["name"] for item in inspect(sync).get_indexes("broadcast_deliveries")
                }
            )
            delivery_indexes = await connection.run_sync(
                lambda sync: {
                    item["name"] for item in inspect(sync).get_indexes("notification_deliveries")
                }
            )
            broadcast_indexes = await connection.run_sync(
                lambda sync: {item["name"] for item in inspect(sync).get_indexes("broadcasts")}
            )

        assert set(Base.metadata.tables) <= tables
        assert {"ix_events_starts_at", "ix_events_available_starts_at"} <= event_indexes
        assert "ix_notification_outbox_pending_available" in outbox_indexes
        assert "ix_notification_outbox_claimable" in outbox_indexes
        assert "uq_notification_outbox_active_batch_key" in outbox_indexes
        assert "ix_domain_changes_unmaterialized" in change_indexes
        assert "ix_broadcast_deliveries_claimable" in broadcast_delivery_indexes
        assert "ix_broadcast_deliveries_active_user_id" in broadcast_delivery_indexes
        assert "ix_notification_deliveries_outbox_id_status" in delivery_indexes
        assert "ix_notification_deliveries_unbundled_user_id_id" in delivery_indexes
        assert "ix_broadcasts_pending_report" in broadcast_indexes
    finally:
        await engine.dispose()


def test_migrated_schema_matches_sqlalchemy_metadata(
    alembic_runner: Callable[..., None],
) -> None:
    alembic_runner(command.check)


@pytest.mark.asyncio
async def test_subscription_modes_are_mutually_exclusive(migrated_database_url: str) -> None:
    engine = create_async_engine(migrated_database_url)
    try:
        async with engine.begin() as connection:
            user_id = await connection.scalar(
                text("INSERT INTO users (telegram_id) VALUES (1000001) RETURNING id")
            )
            await connection.execute(
                text(
                    "INSERT INTO subscription_settings (user_id, subscribe_all) "
                    "VALUES (:user_id, false)"
                ),
                {"user_id": user_id},
            )
            await connection.execute(
                text(
                    "INSERT INTO subscription_categories (user_id, category) "
                    "VALUES (:user_id, 'ai_data')"
                ),
                {"user_id": user_id},
            )

        async with engine.connect() as connection:
            transaction = await connection.begin()
            with pytest.raises(IntegrityError):
                await connection.execute(
                    text(
                        "UPDATE subscription_settings SET subscribe_all = true "
                        "WHERE user_id = :user_id"
                    ),
                    {"user_id": user_id},
                )
            await transaction.rollback()

        async with engine.begin() as connection:
            await connection.execute(
                text("DELETE FROM subscription_categories WHERE user_id = :user_id"),
                {"user_id": user_id},
            )
            await connection.execute(
                text(
                    "UPDATE subscription_settings SET subscribe_all = true WHERE user_id = :user_id"
                ),
                {"user_id": user_id},
            )

        async with engine.connect() as connection:
            transaction = await connection.begin()
            with pytest.raises(IntegrityError):
                await connection.execute(
                    text(
                        "INSERT INTO subscription_categories (user_id, category) "
                        "VALUES (:user_id, 'other')"
                    ),
                    {"user_id": user_id},
                )
            await transaction.rollback()
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_localization_category_and_delivery_uniqueness(
    migrated_database_url: str,
) -> None:
    engine = create_async_engine(migrated_database_url)
    try:
        async with engine.begin() as connection:
            user_id = await connection.scalar(
                text("INSERT INTO users (telegram_id) VALUES (1000002) RETURNING id")
            )
            event_id = await connection.scalar(
                text(
                    "INSERT INTO events (source_id, source_theme, starts_at) "
                    "VALUES (2000001, 'it', :starts_at) RETURNING id"
                ),
                {"starts_at": datetime.now(UTC)},
            )
            await connection.execute(
                text(
                    "INSERT INTO event_localizations (event_id, locale, title, content_hash) "
                    "VALUES (:event_id, 'ru', 'Title', 'hash')"
                ),
                {"event_id": event_id},
            )
            await connection.execute(
                text(
                    "INSERT INTO event_categories (event_id, category) "
                    "VALUES (:event_id, 'development_it')"
                ),
                {"event_id": event_id},
            )
            change_id = await connection.scalar(
                text(
                    "INSERT INTO domain_changes "
                    "(event_id, event_revision, notification_type) "
                    "VALUES (:event_id, 1, 'new_event') RETURNING id"
                ),
                {"event_id": event_id},
            )
            await connection.execute(
                text(
                    "INSERT INTO notification_deliveries "
                    "(user_id, domain_change_id, event_id, event_revision, notification_type) "
                    "VALUES (:user_id, :change_id, :event_id, 1, 'new_event')"
                ),
                {"user_id": user_id, "change_id": change_id, "event_id": event_id},
            )

        duplicate_statements = (
            (
                "INSERT INTO event_localizations (event_id, locale, title, content_hash) "
                "VALUES (:event_id, 'ru', 'Duplicate', 'hash-2')",
                {"event_id": event_id},
            ),
            (
                "INSERT INTO event_categories (event_id, category) "
                "VALUES (:event_id, 'development_it')",
                {"event_id": event_id},
            ),
            (
                "INSERT INTO notification_deliveries "
                "(user_id, domain_change_id, event_id, event_revision, notification_type) "
                "VALUES (:user_id, :change_id, :event_id, 1, 'new_event')",
                {"user_id": user_id, "change_id": change_id, "event_id": event_id},
            ),
        )
        for statement, parameters in duplicate_statements:
            async with engine.connect() as connection:
                transaction = await connection.begin()
                with pytest.raises(IntegrityError):
                    await connection.execute(text(statement), parameters)
                await transaction.rollback()
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_localized_details_url_migration_preserves_existing_value(
    migrated_database_url: str,
    alembic_runner: Callable[..., None],
) -> None:
    await asyncio.to_thread(alembic_runner, command.downgrade, "0005_operations")

    engine = create_async_engine(migrated_database_url)
    try:
        async with engine.begin() as connection:
            event_id = await connection.scalar(
                text(
                    "INSERT INTO events (source_id, source_theme, starts_at, details_url) "
                    "VALUES (2000006, 'it', :starts_at, 'https://example.test/event') "
                    "RETURNING id"
                ),
                {"starts_at": datetime.now(UTC)},
            )
            await connection.execute(
                text(
                    "INSERT INTO event_localizations (event_id, locale, title, content_hash) "
                    "VALUES (:event_id, 'ru', 'RU', 'ru-hash'), "
                    "(:event_id, 'kz', 'KZ', 'kz-hash')"
                ),
                {"event_id": event_id},
            )
    finally:
        await engine.dispose()

    try:
        await asyncio.to_thread(alembic_runner, command.upgrade, "head")
        engine = create_async_engine(migrated_database_url)
        try:
            async with engine.connect() as connection:
                event_columns = await connection.run_sync(
                    lambda sync: {item["name"] for item in inspect(sync).get_columns("events")}
                )
                localization_columns = await connection.run_sync(
                    lambda sync: {
                        item["name"] for item in inspect(sync).get_columns("event_localizations")
                    }
                )
                rows = await connection.execute(
                    text(
                        "SELECT locale::text, details_url FROM event_localizations "
                        "WHERE event_id = :event_id"
                    ),
                    {"event_id": event_id},
                )

            assert "details_url" not in event_columns
            assert "details_url" in localization_columns
            assert dict(rows.all()) == {
                "ru": "https://example.test/event",
                "kz": "https://example.test/event",
            }
        finally:
            await engine.dispose()
    finally:
        await asyncio.to_thread(alembic_runner, command.upgrade, "head")


@pytest.mark.asyncio
async def test_default_subscription_migration_subscribes_only_unsubscribed_users(
    migrated_database_url: str,
    alembic_runner: Callable[..., None],
) -> None:
    await asyncio.to_thread(alembic_runner, command.downgrade, "0012_hybrid_source")

    engine = create_async_engine(migrated_database_url)
    try:
        async with engine.begin() as connection:
            await connection.execute(
                text("INSERT INTO users (telegram_id) VALUES (3000001), (3000002), (3000003)")
            )
            await connection.execute(
                text(
                    "INSERT INTO subscription_settings (user_id, subscribe_all) "
                    "SELECT id, false FROM users WHERE telegram_id = 3000002"
                )
            )
            await connection.execute(
                text(
                    "INSERT INTO subscription_categories (user_id, category) "
                    "SELECT id, 'ai_data' FROM users WHERE telegram_id = 3000002"
                )
            )
            await connection.execute(
                text(
                    "INSERT INTO subscription_settings (user_id, subscribe_all) "
                    "SELECT id, true FROM users WHERE telegram_id = 3000003"
                )
            )
    finally:
        await engine.dispose()

    try:
        await asyncio.to_thread(alembic_runner, command.upgrade, "head")
        engine = create_async_engine(migrated_database_url)
        try:
            async with engine.connect() as connection:
                settings = await connection.execute(
                    text(
                        "SELECT u.telegram_id, s.subscribe_all FROM users u "
                        "JOIN subscription_settings s ON s.user_id = u.id "
                        "WHERE u.telegram_id BETWEEN 3000001 AND 3000003"
                    )
                )
                categories = await connection.execute(
                    text(
                        "SELECT u.telegram_id, c.category::text FROM users u "
                        "JOIN subscription_categories c ON c.user_id = u.id "
                        "WHERE u.telegram_id BETWEEN 3000001 AND 3000003"
                    )
                )

            assert dict(settings.tuples().all()) == {
                3000001: True,
                3000002: False,
                3000003: True,
            }
            assert categories.tuples().all() == [(3000002, "ai_data")]
        finally:
            async with engine.begin() as connection:
                await connection.execute(
                    text("DELETE FROM users WHERE telegram_id BETWEEN 3000001 AND 3000003")
                )
            await engine.dispose()
    finally:
        await asyncio.to_thread(alembic_runner, command.upgrade, "head")


@pytest.mark.asyncio
async def test_postgresql_enums_round_trip_as_domain_enum_members(
    migrated_database_url: str,
) -> None:
    engine = create_async_engine(migrated_database_url)
    try:
        async with engine.begin() as connection:
            event_id = await connection.scalar(
                text(
                    "INSERT INTO events (source_id, source_theme, starts_at, event_format, state) "
                    "VALUES (2000007, 'marketing', :starts_at, 'hybrid', 'active') RETURNING id"
                ),
                {"starts_at": datetime.now(UTC)},
            )
        async_session = async_sessionmaker(engine, expire_on_commit=False)
        async with async_session() as session:
            event = await session.get(Event, event_id)

        assert event is not None
        assert event.source_theme is SourceTheme.MARKETING
        assert event.event_format is EventFormat.HYBRID
        assert event.state is EventState.ACTIVE
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_batch_key_is_unique_only_among_active_outboxes(
    migrated_database_url: str,
    alembic_runner: Callable[..., None],
) -> None:
    engine = create_async_engine(migrated_database_url)
    insert = text(
        "INSERT INTO notification_outbox (user_id, batch_id, batch_key, status, payload) "
        "VALUES (:user_id, gen_random_uuid(), 'quiet:key', "
        "CAST(:status AS delivery_status), '{}')"
    )
    try:
        async with engine.begin() as connection:
            user_id = await connection.scalar(
                text("INSERT INTO users (telegram_id) VALUES (4000001) RETURNING id")
            )
            for status in ("blocked", "failed", "sent", "sent", "pending"):
                await connection.execute(insert, {"user_id": user_id, "status": status})
        for status in ("pending", "retry_wait", "processing"):
            async with engine.connect() as connection:
                transaction = await connection.begin()
                with pytest.raises(IntegrityError):
                    await connection.execute(insert, {"user_id": user_id, "status": status})
                await transaction.rollback()
        await engine.dispose()

        # The accumulated repeats must not stop the downgrade to the plain UNIQUE.
        await asyncio.to_thread(alembic_runner, command.downgrade, "0014_mass_missing")
        engine = create_async_engine(migrated_database_url)
        async with engine.connect() as connection:
            rows = (
                await connection.execute(
                    text(
                        "SELECT status::text, batch_key FROM notification_outbox "
                        "WHERE user_id = :user_id"
                    ),
                    {"user_id": user_id},
                )
            ).all()
        assert len(rows) == 5
        assert len({key for _, key in rows}) == 5
        # The batch still waiting to be sent keeps the key the old code looks up.
        assert [status for status, key in rows if key == "quiet:key"] == ["pending"]
    finally:
        await engine.dispose()
        await asyncio.to_thread(alembic_runner, command.upgrade, "head")
        engine = create_async_engine(migrated_database_url)
        async with engine.begin() as connection:
            await connection.execute(text("DELETE FROM users WHERE telegram_id = 4000001"))
        await engine.dispose()


@pytest.mark.asyncio
async def test_skipped_status_migration_downgrades_and_upgrades_again(
    migrated_database_url: str,
    alembic_runner: Callable[..., None],
) -> None:
    async def schema() -> tuple[list[str], list[tuple[str, str]], list[str]]:
        engine = create_async_engine(migrated_database_url)
        try:
            async with engine.connect() as connection:
                labels = await connection.scalars(
                    text("SELECT unnest(enum_range(NULL::delivery_status))::text")
                )
                indexes = await connection.execute(
                    text(
                        "SELECT indexname, indexdef FROM pg_indexes WHERE tablename IN "
                        "('notification_outbox', 'notification_deliveries', "
                        "'broadcast_deliveries') ORDER BY indexname"
                    )
                )
                defaults = await connection.scalars(
                    text(
                        "SELECT column_default FROM information_schema.columns "
                        "WHERE udt_name = 'delivery_status' ORDER BY table_name"
                    )
                )
                return (
                    list(labels),
                    [(name, definition) for name, definition in indexes],
                    list(defaults),
                )
        finally:
            await engine.dispose()

    statuses = ["pending", "processing", "sent", "retry_wait", "failed", "blocked"]
    before = await schema()
    assert before[0] == [*statuses, "skipped"]
    assert len(before[2]) == 3
    engine = create_async_engine(migrated_database_url)
    async with engine.begin() as connection:
        user_id = await connection.scalar(
            text("INSERT INTO users (telegram_id) VALUES (4000011) RETURNING id")
        )
        event_id = await connection.scalar(
            text(
                "INSERT INTO events (source_id, source_theme, starts_at) "
                "VALUES (2000011, 'it', now()) RETURNING id"
            )
        )
        for number, status in enumerate((*statuses, "skipped"), start=1):
            outbox_id = await connection.scalar(
                text(
                    "INSERT INTO notification_outbox "
                    "(user_id, batch_id, batch_key, status, payload) VALUES (:user_id, "
                    "gen_random_uuid(), :key, CAST(:status AS delivery_status), '{}') RETURNING id"
                ),
                {"user_id": user_id, "key": f"key:{number}", "status": status},
            )
            await connection.execute(
                text(
                    "WITH change AS (INSERT INTO domain_changes "
                    "(event_id, event_revision, notification_type) "
                    "VALUES (:event_id, :revision, 'important_change') RETURNING id) "
                    "INSERT INTO notification_deliveries (user_id, domain_change_id, event_id, "
                    "outbox_id, event_revision, notification_type, status) "
                    "SELECT :user_id, id, :event_id, :outbox_id, :revision, 'important_change', "
                    "CAST(:status AS delivery_status) FROM change"
                ),
                {
                    "event_id": event_id,
                    "revision": number,
                    "user_id": user_id,
                    "outbox_id": outbox_id,
                    "status": status,
                },
            )
    await engine.dispose()
    try:
        await asyncio.to_thread(alembic_runner, command.downgrade, "0015_active_batch_key")
        down = await schema()
        engine = create_async_engine(migrated_database_url)
        async with engine.connect() as connection:
            stored = (
                await connection.execute(
                    text(
                        "SELECT outbox.status::text, delivery.status::text "
                        "FROM notification_outbox AS outbox "
                        "JOIN notification_deliveries AS delivery "
                        "ON delivery.outbox_id = outbox.id "
                        "WHERE outbox.user_id = :user_id ORDER BY outbox.id"
                    ),
                    {"user_id": user_id},
                )
            ).all()
        await engine.dispose()
    finally:
        await asyncio.to_thread(alembic_runner, command.upgrade, "head")
        engine = create_async_engine(migrated_database_url)
        async with engine.begin() as connection:
            await connection.execute(text("DELETE FROM users WHERE telegram_id = 4000011"))
            await connection.execute(text("DELETE FROM events WHERE source_id = 2000011"))
        await engine.dispose()

    # Added by a later migration.
    indexes = [item for item in before[1] if item[0] != "uq_notification_outbox_reminder_key"]
    assert down == (statuses, indexes, before[2])
    # The previous version must neither send skipped notifications nor report them as failed.
    assert stored == [(status, status) for status in (*statuses, "sent")]
    assert await schema() == before


@pytest.mark.asyncio
async def test_broadcast_locale_migration_keeps_the_user_locale_type(
    migrated_database_url: str,
    alembic_runner: Callable[..., None],
) -> None:
    async def schema() -> tuple[list[tuple[str, str]], list[str]]:
        engine = create_async_engine(migrated_database_url)
        try:
            async with engine.connect() as connection:
                columns = await connection.execute(
                    text(
                        "SELECT udt_name, is_nullable FROM information_schema.columns "
                        "WHERE table_name = 'broadcast_deliveries' AND column_name = 'locale'"
                    )
                )
                labels = await connection.scalars(
                    text("SELECT unnest(enum_range(NULL::locale))::text")
                )
                return [(name, nullable) for name, nullable in columns], list(labels)
        finally:
            await engine.dispose()

    assert await schema() == ([("locale", "YES")], ["ru", "kz"])
    try:
        await asyncio.to_thread(alembic_runner, command.downgrade, "0016_skipped_delivery")
        assert await schema() == ([], ["ru", "kz"])
    finally:
        await asyncio.to_thread(alembic_runner, command.upgrade, "head")
    assert await schema() == ([("locale", "YES")], ["ru", "kz"])


@pytest.mark.asyncio
async def test_hidden_at_migration_backfills_already_hidden_events(
    migrated_database_url: str,
    alembic_runner: Callable[..., None],
) -> None:
    updated_at = datetime(2030, 1, 5, tzinfo=UTC)
    cancelled_at = datetime(2030, 1, 3, tzinfo=UTC)
    await asyncio.to_thread(alembic_runner, command.downgrade, "0017_broadcast_locale")
    engine = create_async_engine(migrated_database_url)
    try:
        async with engine.begin() as connection:
            ids = {}
            for source_id, state in ((2000021, "hidden"), (2000022, "hidden"), (2000023, "active")):
                ids[source_id] = await connection.scalar(
                    text(
                        "INSERT INTO events (source_id, source_theme, starts_at, state, "
                        "updated_at) VALUES (:source_id, 'it', :updated_at, "
                        "CAST(:state AS event_state), :updated_at) RETURNING id"
                    ),
                    {"source_id": source_id, "state": state, "updated_at": updated_at},
                )
            changes = (
                (2000021, 1, "cancellation", cancelled_at - timedelta(days=1)),
                (2000021, 2, "cancellation", cancelled_at),
                (2000021, 3, "important_change", cancelled_at + timedelta(days=1)),
                (2000022, 1, "important_change", cancelled_at),
                (2000023, 1, "cancellation", cancelled_at),
            )
            for source_id, revision, kind, created_at in changes:
                await connection.execute(
                    text(
                        "INSERT INTO domain_changes "
                        "(event_id, event_revision, notification_type, created_at) VALUES "
                        "(:event_id, :revision, CAST(:kind AS notification_type), :created_at)"
                    ),
                    {
                        "event_id": ids[source_id],
                        "revision": revision,
                        "kind": kind,
                        "created_at": created_at,
                    },
                )
        await engine.dispose()

        await asyncio.to_thread(alembic_runner, command.upgrade, "head")

        engine = create_async_engine(migrated_database_url)
        async with engine.connect() as connection:
            rows = await connection.execute(
                text(
                    "SELECT source_id, hidden_at, updated_at FROM events "
                    "WHERE source_id BETWEEN 2000021 AND 2000023 ORDER BY source_id"
                )
            )
            assert [tuple(row) for row in rows] == [
                (2000021, cancelled_at, updated_at),
                (2000022, updated_at, updated_at),
                (2000023, None, updated_at),
            ]
    finally:
        await engine.dispose()
        await asyncio.to_thread(alembic_runner, command.upgrade, "head")
        engine = create_async_engine(migrated_database_url)
        async with engine.begin() as connection:
            await connection.execute(
                text("DELETE FROM events WHERE source_id BETWEEN 2000021 AND 2000023")
            )
        await engine.dispose()


@pytest.mark.asyncio
async def test_downgrade_of_stage_four_removes_reminders_but_not_digests(
    migrated_database_url: str,
    alembic_runner: Callable[..., None],
) -> None:
    keys = ("reminder:1:2:2030-01-10T10:00:00+00:00:day", "digest:1:abc")
    engine = create_async_engine(migrated_database_url)
    try:
        async with engine.begin() as connection:
            user_id = await connection.scalar(
                text("INSERT INTO users (telegram_id) VALUES (4000031) RETURNING id")
            )
            for key in keys:
                await connection.execute(
                    text(
                        "INSERT INTO notification_outbox (user_id, batch_id, batch_key, payload) "
                        "VALUES (:user_id, gen_random_uuid(), :key, '{}')"
                    ),
                    {"user_id": user_id, "key": key},
                )
        await engine.dispose()
        await asyncio.to_thread(alembic_runner, command.downgrade, "0018_hidden_at")
        async with engine.connect() as connection:
            kept = await connection.scalars(
                text("SELECT batch_key FROM notification_outbox WHERE user_id = :user_id"),
                {"user_id": user_id},
            )
            assert kept.all() == [keys[1]]
            assert await connection.scalar(text("SELECT to_regclass('event_attendance')")) is None
        await engine.dispose()
    finally:
        await asyncio.to_thread(alembic_runner, command.upgrade, "head")
        async with engine.begin() as connection:
            await connection.execute(text("DELETE FROM users WHERE telegram_id = 4000031"))
        await engine.dispose()
