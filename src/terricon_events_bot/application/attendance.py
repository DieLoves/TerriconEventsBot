from __future__ import annotations

from datetime import datetime

from sqlalchemy import delete, literal, or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.sql.elements import ColumnElement

from terricon_events_bot.application.clock import Clock, SystemClock, as_utc
from terricon_events_bot.domain.enums import EventState
from terricon_events_bot.domain.event_kinds import PROGRAM_KINDS, source_types
from terricon_events_bot.infrastructure.models import Event, EventAttendance


class AttendanceService:
    """«Пойду»: the events a user is going to."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        clock: Clock | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._clock = clock or SystemClock()

    async def status(self, user_id: int, event_id: int) -> bool | None:
        """Tell whether the user is going; None when the event cannot be marked."""
        marked = (
            select(EventAttendance.event_id)
            .where(EventAttendance.event_id == Event.id, EventAttendance.user_id == user_id)
            .exists()
        )
        async with self._session_factory() as session:
            going: bool | None = await session.scalar(
                select(marked).where(Event.id == event_id, *self._can_be_marked(self._now()))
            )
        return going

    async def set(self, user_id: int, event_id: int, *, going: bool) -> None:
        """Set or remove the mark; an event that cannot be marked is left alone."""
        now = self._now()
        async with self._session_factory() as session:
            async with session.begin():
                if not going:
                    await session.execute(
                        delete(EventAttendance).where(
                            EventAttendance.user_id == user_id,
                            EventAttendance.event_id == event_id,
                        )
                    )
                    return
                await session.execute(
                    pg_insert(EventAttendance)
                    .from_select(
                        ["user_id", "event_id", "marked_at"],
                        select(
                            literal(user_id, EventAttendance.user_id.type),
                            Event.id,
                            literal(now, EventAttendance.marked_at.type),
                        ).where(Event.id == event_id, *self._can_be_marked(now)),
                    )
                    # A repeated tap keeps the time of the first one: reminders depend on it.
                    .on_conflict_do_nothing()
                )

    @staticmethod
    def _can_be_marked(now: datetime) -> tuple[ColumnElement[bool], ...]:
        return (
            Event.starts_at > now,
            Event.is_available.is_(True),
            Event.state == EventState.ACTIVE,
            # The date of a program is the start of enrolment, not a meeting.
            or_(
                Event.event_type.is_(None),
                Event.event_type.not_in(source_types(*PROGRAM_KINDS)),
            ),
        )

    def _now(self) -> datetime:
        return as_utc(self._clock.now(), "Attendance")
