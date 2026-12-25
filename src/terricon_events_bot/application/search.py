from __future__ import annotations

from sqlalchemy import delete
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from terricon_events_bot.infrastructure.models import FsmState


class SearchInput:
    """Input mode of a user whose next message is a search query."""

    _SCOPE = "search"
    _STATE = "text"

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory

    async def begin(self, user_id: int) -> None:
        async with self._session_factory() as session:
            async with session.begin():
                await session.execute(
                    pg_insert(FsmState)
                    .values(user_id=user_id, scope=self._SCOPE, state=self._STATE, data={})
                    .on_conflict_do_nothing()
                )

    async def is_active(self, user_id: int) -> bool:
        async with self._session_factory() as session:
            return await session.get(FsmState, (user_id, self._SCOPE)) is not None

    async def finish(self, user_id: int) -> bool:
        """Leave the mode; False when the user has left it already."""
        async with self._session_factory() as session:
            async with session.begin():
                left = await session.scalar(
                    delete(FsmState)
                    .where(FsmState.user_id == user_id, FsmState.scope == self._SCOPE)
                    .returning(FsmState.user_id)
                )
        return left is not None
