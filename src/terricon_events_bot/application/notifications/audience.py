from __future__ import annotations

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from terricon_events_bot.domain.enums import CategorySlug, NotificationType
from terricon_events_bot.domain.event_kinds import is_program
from terricon_events_bot.infrastructure.models import (
    DomainChange,
    Event,
    EventAttendance,
    SubscriptionCategory,
    SubscriptionSettings,
    User,
)


async def recipient_ids(session: AsyncSession, change: DomainChange) -> tuple[int, ...]:
    """Users to be told about the change: subscribers and those who are going to the event."""
    event_type = await session.scalar(select(Event.event_type).where(Event.id == change.event_id))
    # Programs have their own opt-in, independent of event categories.
    interested = (
        User.program_notifications.is_(True) if is_program(event_type) else _subscribed(change)
    )
    if change.notification_type is not NotificationType.NEW_EVENT:
        interested = or_(
            interested,
            select(EventAttendance.user_id)
            .where(
                EventAttendance.user_id == User.id,
                EventAttendance.event_id == change.event_id,
            )
            .exists(),
        )
    return tuple(
        (
            await session.scalars(
                select(User.id)
                .where(User.is_active.is_(True), User.access_granted.is_(True), interested)
                .order_by(User.id)
            )
        ).all()
    )


def _subscribed(change: DomainChange) -> ColumnElement[bool]:
    condition: ColumnElement[bool] = (
        select(SubscriptionSettings.user_id)
        .where(
            SubscriptionSettings.user_id == User.id,
            SubscriptionSettings.subscribe_all.is_(True),
        )
        .exists()
    )
    categories = [
        category
        for value in {*change.old_categories, *change.new_categories}
        if (category := CategorySlug._value2member_map_.get(value)) is not None
    ]
    if not categories:
        return condition
    return or_(
        condition,
        select(SubscriptionCategory.user_id)
        .where(
            SubscriptionCategory.user_id == User.id,
            SubscriptionCategory.category.in_(categories),
        )
        .exists(),
    )
