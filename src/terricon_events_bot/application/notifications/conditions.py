"""SQL conditions on ``NotificationDelivery`` shared by batching and assembling."""

from __future__ import annotations

from typing import Any

from sqlalchemy import and_, func, or_, select
from sqlalchemy.dialects.postgresql import aggregate_order_by
from sqlalchemy.orm import aliased
from sqlalchemy.sql.elements import ColumnElement
from sqlalchemy.sql.selectable import ScalarSelect

from terricon_events_bot.application.notifications.payload import UNASSEMBLED
from terricon_events_bot.domain.enums import DeliveryStatus, NotificationType
from terricon_events_bot.infrastructure.models import (
    DomainChange,
    EventAttendance,
    NotificationDelivery,
    NotificationOutbox,
)

# Deliveries in these states need nothing more from their batch.
CLOSED_DELIVERY = (DeliveryStatus.SENT, DeliveryStatus.SKIPPED)


def delivery_is_held() -> ColumnElement[bool]:
    """The delivery has to wait for something else about its event.

    Either the event has a change nobody has been assigned yet: a digest assembled now would
    contradict the event or lose what that change completes. Or an earlier message about the
    event is still on its way to the user in a claimed batch and must not be overtaken.
    Among unassembled batches only the later one waits, so they never wait for each other.
    """
    waiting_change = select(DomainChange.id).where(
        DomainChange.event_id == NotificationDelivery.event_id,
        DomainChange.materialized_at.is_(None),
    )
    earlier = aliased(NotificationDelivery)
    batch = aliased(NotificationOutbox)
    unfinished_message = (
        select(earlier.id)
        .join(batch, batch.id == earlier.outbox_id)
        .where(
            earlier.user_id == NotificationDelivery.user_id,
            earlier.event_id == NotificationDelivery.event_id,
            # The part with this event may have been sent already.
            earlier.status.not_in(CLOSED_DELIVERY),
            batch.status.in_((DeliveryStatus.PROCESSING, DeliveryStatus.RETRY_WAIT)),
            or_(
                ~batch.payload.contains(UNASSEMBLED),
                NotificationDelivery.outbox_id.is_(None),
                batch.id < NotificationDelivery.outbox_id,
            ),
        )
    )
    return or_(
        waiting_change.correlate(NotificationDelivery).exists(),
        unfinished_message.correlate(NotificationDelivery).exists(),
    )


def delivery_is_free() -> ColumnElement[bool]:
    """The delivery may be put into a batch now."""
    return and_(
        NotificationDelivery.status == DeliveryStatus.PENDING,
        NotificationDelivery.outbox_id.is_(None),
        ~delivery_is_held(),
    )


def event_is_unannounced() -> ColumnElement[bool]:
    """The announcement never reached the user and nothing else about the event was sent.

    A user who is going to the event found it in the bot and knows it anyway.
    """
    other = aliased(NotificationDelivery)
    same_event = and_(
        other.user_id == NotificationDelivery.user_id,
        other.event_id == NotificationDelivery.event_id,
    )
    lost_announcement = select(other.id).where(
        same_event,
        other.notification_type == NotificationType.NEW_EVENT,
        other.status.in_((DeliveryStatus.SKIPPED, DeliveryStatus.FAILED, DeliveryStatus.BLOCKED)),
    )
    sent = select(other.id).where(same_event, other.status == DeliveryStatus.SENT)
    return and_(
        lost_announcement.correlate(NotificationDelivery).exists(),
        ~sent.correlate(NotificationDelivery).exists(),
        ~user_is_going(),
    )


def user_is_going() -> ColumnElement[bool]:
    """The recipient of the delivery has marked its event with «Пойду»."""
    return (
        select(EventAttendance.event_id)
        .where(
            EventAttendance.user_id == NotificationDelivery.user_id,
            EventAttendance.event_id == NotificationDelivery.event_id,
        )
        .correlate(NotificationDelivery)
        .exists()
    )


def later_changes() -> ScalarSelect[Any]:
    """Data of the changes of the event after the one in ``DomainChange``, oldest first."""
    later = aliased(DomainChange)
    return (
        select(
            func.jsonb_agg(aggregate_order_by(later.change_data, later.event_revision, later.id))
        )
        .where(
            later.event_id == DomainChange.event_id,
            later.event_revision > DomainChange.event_revision,
        )
        .correlate(DomainChange)
        .scalar_subquery()
    )
