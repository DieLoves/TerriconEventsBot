"""Reminders of the events a user is going to."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

from sqlalchemy import and_, func, literal_column, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.sql.elements import ColumnElement

from terricon_events_bot.application.clock import Clock, SystemClock, as_utc
from terricon_events_bot.application.notifications.digest import (
    DigestChunk,
    DigestRenderer,
    ReminderEntry,
)
from terricon_events_bot.application.notifications.event_texts import (
    event_title,
    event_url,
    with_event_texts,
)
from terricon_events_bot.application.notifications.quiet_hours import QuietHours
from terricon_events_bot.domain.enums import DeliveryStatus, EventState, Locale, ReminderKind
from terricon_events_bot.infrastructure.models import (
    Event,
    EventAttendance,
    NotificationOutbox,
    User,
)

# In the order of sending: the reminder an hour before is the urgent one.
_LEAD = {ReminderKind.HOUR: timedelta(hours=1), ReminderKind.DAY: timedelta(days=1)}
_PAYLOAD_KEY = "reminder"


@dataclass(frozen=True, slots=True)
class Reminder:
    event_id: int
    starts_at: datetime
    kind: ReminderKind

    def batch_key(self, user_id: int) -> str:
        starts_at = self.starts_at.astimezone(UTC).isoformat()
        return f"reminder:{user_id}:{self.event_id}:{starts_at}:{self.kind.value}"

    def payload(self) -> dict[str, Any]:
        return {
            "version": 1,
            _PAYLOAD_KEY: {
                "event_id": self.event_id,
                "starts_at": self.starts_at.astimezone(UTC).isoformat(),
                "kind": self.kind.value,
            },
        }

    @classmethod
    def from_payload(cls, payload: Mapping[str, Any]) -> Reminder | None:
        """Read a reminder; None when the batch is a digest."""
        data = payload.get(_PAYLOAD_KEY)
        if data is None:
            return None
        try:
            return cls(
                event_id=int(data["event_id"]),
                starts_at=datetime.fromisoformat(data["starts_at"]),
                kind=ReminderKind(data["kind"]),
            )
        except (KeyError, TypeError, ValueError) as error:
            raise ValueError("Invalid reminder payload") from error


def ignores_quiet_hours() -> ColumnElement[bool]:
    """The batch is a reminder an hour before the start: in the morning it is too late."""
    return NotificationOutbox.payload.contains({_PAYLOAD_KEY: {"kind": ReminderKind.HOUR.value}})


def _is_due(kind: ReminderKind, now: datetime) -> ColumnElement[bool]:
    """The reminder should be sent now to the user of ``EventAttendance`` about ``Event``."""
    lead = _LEAD[kind]
    # From an hour before the start the other reminder says the same.
    too_late = now + _LEAD[ReminderKind.HOUR] if kind is ReminderKind.DAY else now
    return and_(
        Event.starts_at <= now + lead,
        Event.starts_at > too_late,
        Event.is_available.is_(True),
        Event.state == EventState.ACTIVE,
        EventAttendance.marked_at <= Event.starts_at - lead,
    )


class ReminderService:
    """Queues reminders when their time comes, so nothing has to be cancelled or moved."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        quiet_hours: QuietHours,
        *,
        clock: Clock | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._quiet_hours = quiet_hours
        self._clock = clock or SystemClock()

    async def enqueue_due(self) -> int:
        now = as_utc(self._clock.now(), "Reminder")
        async with self._session_factory() as session:
            async with session.begin():
                rows: dict[str, dict[str, object]] = {}
                for kind in _LEAD:
                    available_at = (
                        now if kind is ReminderKind.HOUR else self._quiet_hours.delivery_time(now)
                    )
                    for user_id, event_id, starts_at in await self._due(session, kind, now):
                        reminder = Reminder(event_id, starts_at, kind)
                        key = reminder.batch_key(user_id)
                        rows[key] = {
                            "user_id": user_id,
                            "batch_id": uuid4(),
                            "batch_key": key,
                            "status": DeliveryStatus.PENDING,
                            "payload": reminder.payload(),
                            "available_at": available_at,
                        }
                if not rows:
                    return 0
                # Dropped before anything was sent, but due again: the event was moved back.
                revivable = and_(
                    NotificationOutbox.status == DeliveryStatus.SKIPPED,
                    func.cardinality(NotificationOutbox.telegram_message_ids) == 0,
                )
                # Due reminders stay due after they are sent; most runs stop here.
                known = await session.scalars(
                    select(NotificationOutbox.batch_key).where(
                        NotificationOutbox.batch_key.in_(rows), ~revivable
                    )
                )
                for key in known.all():
                    rows.pop(key, None)
                if not rows:
                    return 0
                insert = pg_insert(NotificationOutbox).values(list(rows.values()))
                queued = await session.scalars(
                    insert.on_conflict_do_update(
                        index_elements=[NotificationOutbox.batch_key],
                        index_where=NotificationOutbox.batch_key.like(
                            literal_column("'reminder:%'")
                        ),
                        set_={
                            "status": insert.excluded.status,
                            "available_at": insert.excluded.available_at,
                        },
                        where=revivable,
                    ).returning(NotificationOutbox.id)
                )
                return len(queued.all())

    @staticmethod
    async def _due(
        session: AsyncSession, kind: ReminderKind, now: datetime
    ) -> list[tuple[int, int, datetime]]:
        result = await session.execute(
            select(EventAttendance.user_id, Event.id, Event.starts_at)
            .join(Event, Event.id == EventAttendance.event_id)
            .join(User, User.id == EventAttendance.user_id)
            .where(_is_due(kind, now), User.is_active.is_(True), User.access_granted.is_(True))
            .order_by(Event.starts_at, EventAttendance.user_id)
        )
        return [row._tuple() for row in result.all()]


async def compose_reminder(
    session: AsyncSession,
    renderer: DigestRenderer,
    reminder: Reminder,
    *,
    user_id: int,
    locale: Locale,
    now: datetime,
) -> DigestChunk | None:
    """Write the message by the state of the event now; None when it is not needed any more."""
    row = (
        await session.execute(
            with_event_texts(
                select(
                    Event.id.label("event_id"),
                    Event.starts_at,
                    Event.event_format,
                    Event.address,
                    Event.event_type,
                )
                .join(EventAttendance, EventAttendance.event_id == Event.id)
                .where(
                    Event.id == reminder.event_id,
                    Event.starts_at == reminder.starts_at,
                    EventAttendance.user_id == user_id,
                    _is_due(reminder.kind, now),
                )
            )
        )
    ).one_or_none()
    if row is None:
        return None
    return renderer.render_reminder(
        ReminderEntry(
            event_id=row.event_id,
            kind=reminder.kind,
            title=event_title(row, locale),
            starts_at=row.starts_at,
            event_format=row.event_format,
            address=row.address,
            url=event_url(row, locale),
            event_type=row.event_type,
        ),
        locale,
        now,
    )
