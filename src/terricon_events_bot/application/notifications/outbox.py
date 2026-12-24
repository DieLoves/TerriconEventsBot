from __future__ import annotations

import hashlib
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from itertools import batched
from uuid import uuid4

from sqlalchemy import and_, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from terricon_events_bot.application.clock import Clock, SystemClock, as_utc
from terricon_events_bot.application.notifications.audience import recipient_ids
from terricon_events_bot.application.notifications.conditions import delivery_is_free
from terricon_events_bot.application.notifications.payload import UNASSEMBLED, is_unassembled
from terricon_events_bot.application.notifications.quiet_hours import QuietHours, local_day_start
from terricon_events_bot.application.recipients import ACTIVE_DELIVERY
from terricon_events_bot.domain.enums import (
    ClassificationStatus,
    DeliveryStatus,
    NotificationType,
)
from terricon_events_bot.domain.event_kinds import PROGRAM_KINDS, source_types
from terricon_events_bot.infrastructure.models import (
    DomainChange,
    Event,
    EventClassification,
    NotificationDelivery,
    NotificationOutbox,
    User,
)

# How long a change of a known event waits for its reclassification.
_CLASSIFICATION_WAIT = timedelta(minutes=30)
_INSERT_BATCH_SIZE = 1000


@dataclass(frozen=True, slots=True)
class MaterializeResult:
    changes: int
    deliveries: int
    outboxes: int


class OutboxService:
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

    async def materialize(self, *, limit: int = 200) -> MaterializeResult:
        if limit <= 0:
            raise ValueError("Materialization limit must be positive")
        now = self._now()
        async with self._session_factory() as session:
            async with session.begin():
                changes = await self._ready_changes(session, limit, now)
                ended_event_ids, started_event_ids = await self._past_event_ids(
                    session, {change.event_id for change in changes}, now
                )
                inserted = 0
                for change in changes:
                    # Source updates once the event has started (recording links, archive
                    # cleanup) are not actionable for subscribers. A new event stays
                    # current until the end of its local day, like in the catalog.
                    silenced = change.event_id in (
                        started_event_ids
                        if change.notification_type is not NotificationType.NEW_EVENT
                        else ended_event_ids
                    )
                    if not silenced:
                        inserted += await self._add_deliveries(
                            session, change, await recipient_ids(session, change)
                        )
                    change.materialized_at = now
                await session.flush()
                # Not only the recipients of these changes: a delivery held earlier is free
                # once nothing about its event is waiting, whoever that was for.
                user_ids = tuple(
                    (
                        await session.scalars(
                            select(NotificationDelivery.user_id)
                            .where(delivery_is_free())
                            .distinct()
                            .order_by(NotificationDelivery.user_id)
                        )
                    ).all()
                )
                outboxes = 0
                for user_id in user_ids:
                    if await self._bundle_user(session, user_id, now):
                        outboxes += 1
                return MaterializeResult(len(changes), inserted, outboxes)

    @staticmethod
    async def _ready_changes(
        session: AsyncSession, limit: int, now: datetime
    ) -> Sequence[DomainChange]:
        """Lock the oldest changes that have nothing more to wait for."""
        # Filtered in SQL so that waiting changes do not take the batch limit.
        classification_pending = (
            select(EventClassification.event_id)
            .where(
                EventClassification.event_id == DomainChange.event_id,
                EventClassification.status.in_(
                    (ClassificationStatus.PENDING, ClassificationStatus.RETRY_WAIT)
                ),
            )
            .exists()
        )
        # Program recipients do not depend on categories, so there is nothing to wait for.
        program_event = (
            select(Event.id)
            .where(
                Event.id == DomainChange.event_id,
                Event.event_type.in_(source_types(*PROGRAM_KINDS)),
            )
            .exists()
        )
        wait_expired = and_(
            DomainChange.notification_type != NotificationType.NEW_EVENT,
            DomainChange.created_at <= now - _CLASSIFICATION_WAIT,
        )
        return (
            await session.scalars(
                select(DomainChange)
                .where(
                    DomainChange.materialized_at.is_(None),
                    or_(~classification_pending, program_event, wait_expired),
                )
                .order_by(DomainChange.id)
                .limit(limit)
                .with_for_update(skip_locked=True)
            )
        ).all()

    @staticmethod
    async def _add_deliveries(
        session: AsyncSession, change: DomainChange, user_ids: Sequence[int]
    ) -> int:
        inserted = 0
        for batch in batched(user_ids, _INSERT_BATCH_SIZE, strict=False):
            statement = pg_insert(NotificationDelivery).values(
                [
                    {
                        "user_id": user_id,
                        "domain_change_id": change.id,
                        "event_id": change.event_id,
                        "event_revision": change.event_revision,
                        "notification_type": change.notification_type,
                        "status": DeliveryStatus.PENDING,
                    }
                    for user_id in batch
                ]
            )
            result = await session.execute(
                statement.on_conflict_do_nothing(
                    constraint="uq_notification_deliveries_idempotency"
                ).returning(NotificationDelivery.id)
            )
            inserted += len(result.scalars().all())
        return inserted

    async def _past_event_ids(
        self, session: AsyncSession, event_ids: set[int], now: datetime
    ) -> tuple[set[int], set[int]]:
        """Return events whose local day has ended and events that have started."""
        today_start = local_day_start(now, self._quiet_hours.timezone)
        rows = (
            await session.execute(
                select(Event.id, Event.starts_at).where(
                    Event.id.in_(event_ids), Event.starts_at <= now
                )
            )
        ).tuples()
        started: set[int] = set()
        ended: set[int] = set()
        for event_id, starts_at in rows:
            started.add(event_id)
            if starts_at < today_start:
                ended.add(event_id)
        return ended, started

    async def _bundle_user(self, session: AsyncSession, user_id: int, now: datetime) -> bool:
        user = await session.scalar(select(User).where(User.id == user_id).with_for_update())
        if user is None:
            return False
        pending_ids = tuple(
            (
                await session.scalars(
                    select(NotificationDelivery.id)
                    .where(NotificationDelivery.user_id == user_id, delivery_is_free())
                    .order_by(NotificationDelivery.id)
                )
            ).all()
        )
        if not pending_ids:
            return False
        if not user.is_active or not user.access_granted:
            await session.execute(
                update(NotificationDelivery)
                .where(NotificationDelivery.id.in_(pending_ids))
                .values(status=DeliveryStatus.BLOCKED, last_error_code="inactive_user")
            )
            return False
        available_at = self._quiet_hours.delivery_time(now)
        active = (
            await session.scalars(
                select(NotificationOutbox)
                .where(
                    NotificationOutbox.user_id == user_id,
                    NotificationOutbox.status.in_(ACTIVE_DELIVERY),
                )
                .order_by(NotificationOutbox.id)
                .with_for_update()
            )
        ).all()
        # Changes of one event are summed up only within a batch, so a waiting batch takes
        # everything new, also a night one in the morning. Only a batch that is still to be
        # assembled can: the parts of an assembled one never change.
        outbox = next(
            (
                item
                for item in active
                if item.status is DeliveryStatus.PENDING
                and item.available_at <= available_at
                and is_unassembled(item.payload)
            ),
            None,
        )
        created = outbox is None
        if outbox is None:
            outbox = self._new_outbox(user_id, pending_ids, active, available_at, now)
            session.add(outbox)
            await session.flush()
        await session.execute(
            update(NotificationDelivery)
            .where(NotificationDelivery.id.in_(pending_ids))
            .values(outbox_id=outbox.id)
        )
        return created

    @staticmethod
    def _new_outbox(
        user_id: int,
        delivery_ids: Sequence[int],
        active: Sequence[NotificationOutbox],
        available_at: datetime,
        now: datetime,
    ) -> NotificationOutbox:
        batch_id = uuid4()
        if available_at > now:
            batch_key = f"quiet:{user_id}:{available_at.isoformat()}"
        else:
            digest = hashlib.sha256(
                ",".join(str(item) for item in delivery_ids).encode()
            ).hexdigest()
            batch_key = f"digest:{user_id}:{digest}"
        # A delivery detached from a batch still in sending may lead to the same key.
        if any(item.batch_key == batch_key for item in active):
            batch_key = f"{batch_key}:{batch_id}"
        return NotificationOutbox(
            user_id=user_id,
            batch_id=batch_id,
            batch_key=batch_key,
            status=DeliveryStatus.PENDING,
            payload=dict(UNASSEMBLED),
            available_at=available_at,
        )

    def _now(self) -> datetime:
        return as_utc(self._clock.now(), "Outbox")
