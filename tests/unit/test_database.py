import pytest

from terricon_events_bot.infrastructure.database import (
    create_engine,
    normalize_async_database_url,
)


def test_sync_postgres_url_is_normalized_for_asyncpg() -> None:
    assert (
        normalize_async_database_url("postgresql://user:pass@db/events")
        == "postgresql+asyncpg://user:pass@db/events"
    )


@pytest.mark.asyncio
async def test_engine_can_be_composed_without_connecting() -> None:
    engine = create_engine("postgresql://user:pass@db/events")

    assert engine.url.drivername == "postgresql+asyncpg"
    assert engine.sync_engine.hide_parameters is True

    await engine.dispose()
