from __future__ import annotations

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from terricon_events_bot.domain.enums import CategorySlug
from terricon_events_bot.domain.event_kinds import is_program
from terricon_events_bot.infrastructure.models import (
    DomainChange,
    Event,
    SubscriptionCategory,
    SubscriptionSettings,
    User,
)


async def recipient_ids(session: AsyncSession, change: DomainChange) -> tuple[int, ...]:
    """Users to be told about the change."""
    event_type = await session.scalar(select(Event.event_type).where(Event.id == change.event_id))
    if is_program(event_type):
        # Programs have their own opt-in, independent of event categories.
        return tuple(
            (
                await session.scalars(
                    select(User.id)
                    .where(
                        User.is_active.is_(True),
                        User.access_granted.is_(True),
                        User.program_notifications.is_(True),
                    )
                    .order_by(User.id)
                )
            ).all()
        )
    category_values = set(change.old_categories) | set(change.new_categories)
    categories = [
        category
        for value in category_values
        if (category := CategorySlug._value2member_map_.get(value)) is not None
    ]
    subscription_condition: ColumnElement[bool] = SubscriptionSettings.subscribe_all.is_(True)
    if categories:
        subscription_condition = or_(
            subscription_condition,
            select(SubscriptionCategory.user_id)
            .where(
                SubscriptionCategory.user_id == User.id,
                SubscriptionCategory.category.in_(categories),
            )
            .exists(),
        )
    return tuple(
        (
            await session.scalars(
                select(User.id)
                .join(SubscriptionSettings, SubscriptionSettings.user_id == User.id)
                .where(
                    User.is_active.is_(True),
                    User.access_granted.is_(True),
                    subscription_condition,
                )
                .order_by(User.id)
            )
        ).all()
    )
