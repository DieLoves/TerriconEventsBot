"""Recipient state shared by digests, broadcasts and user profiles."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from terricon_events_bot.domain.enums import BroadcastStatus, DeliveryStatus
from terricon_events_bot.infrastructure.models import (
    Broadcast,
    BroadcastDelivery,
    NotificationDelivery,
    NotificationOutbox,
    User,
)

# Deliveries and batches in these states are still going to be sent.
ACTIVE_DELIVERY = (
    DeliveryStatus.PENDING,
    DeliveryStatus.PROCESSING,
    DeliveryStatus.RETRY_WAIT,
)


async def disable_recipient(session: AsyncSession, user_id: int, code: str, now: datetime) -> None:
    """Stop everything addressed to a user who cannot be reached any more."""
    broadcast_ids = set(
        (
            await session.scalars(
                select(BroadcastDelivery.broadcast_id).where(
                    BroadcastDelivery.user_id == user_id,
                    BroadcastDelivery.status.in_(ACTIVE_DELIVERY),
                )
            )
        ).all()
    )
    await session.execute(update(User).where(User.id == user_id).values(is_active=False))
    await session.execute(
        update(NotificationOutbox)
        .where(
            NotificationOutbox.user_id == user_id,
            NotificationOutbox.status.in_(ACTIVE_DELIVERY),
        )
        .values(status=DeliveryStatus.BLOCKED, locked_at=None, last_error_code=code[:128])
    )
    await session.execute(
        update(NotificationDelivery)
        .where(
            NotificationDelivery.user_id == user_id,
            NotificationDelivery.status.in_(ACTIVE_DELIVERY),
        )
        .values(status=DeliveryStatus.BLOCKED, last_error_code=code[:128])
    )
    await session.execute(
        update(BroadcastDelivery)
        .where(
            BroadcastDelivery.user_id == user_id,
            BroadcastDelivery.status.in_(ACTIVE_DELIVERY),
        )
        .values(status=DeliveryStatus.BLOCKED, locked_at=None, last_error_code=code[:128])
    )
    for broadcast_id in sorted(broadcast_ids):
        await refresh_broadcast(session, broadcast_id, now)


async def broadcast_delivery_counts(
    session: AsyncSession, broadcast_id: int
) -> dict[DeliveryStatus, int]:
    rows = (
        await session.execute(
            select(BroadcastDelivery.status, func.count())
            .where(BroadcastDelivery.broadcast_id == broadcast_id)
            .group_by(BroadcastDelivery.status)
        )
    ).all()
    return {status: count for status, count in rows}


async def refresh_broadcast(
    session: AsyncSession,
    broadcast_id: int,
    now: datetime,
    *,
    recipients_removed: bool = False,
) -> None:
    """Recount a broadcast after its deliveries changed; complete it when none is left."""
    broadcast = await session.get(Broadcast, broadcast_id, with_for_update=True)
    if broadcast is None:
        return
    await session.flush()
    counts = await broadcast_delivery_counts(session, broadcast_id)
    if recipients_removed:
        broadcast.total_count = sum(counts.values())
    broadcast.sent_count = counts.get(DeliveryStatus.SENT, 0)
    broadcast.failed_count = counts.get(DeliveryStatus.FAILED, 0) + counts.get(
        DeliveryStatus.BLOCKED, 0
    )
    if not any(counts.get(status, 0) for status in ACTIVE_DELIVERY) and broadcast.status in (
        BroadcastStatus.READY,
        BroadcastStatus.RUNNING,
    ):
        broadcast.status = BroadcastStatus.COMPLETED
        broadcast.completed_at = now
