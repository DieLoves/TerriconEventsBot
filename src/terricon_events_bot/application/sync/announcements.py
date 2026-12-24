"""Classification queue entries and domain changes, the input of notifications."""

from __future__ import annotations

from collections.abc import Collection, Mapping
from datetime import UTC, datetime
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from terricon_events_bot.domain.enums import ClassificationStatus, NotificationType
from terricon_events_bot.infrastructure.models import DomainChange, Event, EventClassification


def awaits_announcement(classification: EventClassification | None) -> bool:
    """The new event has not been announced yet, so its changes need no notification."""
    return classification is not None and bool(classification.result_metadata.get("notify_new"))


def queue_classification(
    session: AsyncSession,
    event: Event,
    classification: EventClassification | None,
    *,
    semantic_hash: str,
    notify_new: bool,
    now: datetime,
) -> EventClassification:
    metadata: dict[str, object] = {
        "notify_new": notify_new or awaits_announcement(classification),
        "queued_revision": event.revision,
    }
    if classification is None:
        classification = EventClassification(
            event_id=event.id,
            status=ClassificationStatus.PENDING,
            semantic_hash=semantic_hash,
            attempts=0,
            input_tokens=0,
            output_tokens=0,
            cost_usd=Decimal("0"),
            first_attempt_at=now,
            next_attempt_at=now,
            result_metadata=metadata,
            created_at=now,
        )
        session.add(classification)
        return classification

    classification.status = ClassificationStatus.PENDING
    classification.semantic_hash = semantic_hash
    classification.model = None
    classification.prompt_version = None
    classification.attempts = 0
    classification.input_tokens = 0
    classification.output_tokens = 0
    classification.cost_usd = Decimal("0")
    classification.first_attempt_at = now
    classification.next_attempt_at = now
    classification.classified_at = None
    classification.last_error_code = None
    classification.result_metadata = metadata
    return classification


async def release_ready_new_event(
    session: AsyncSession,
    event: Event,
    classification: EventClassification,
    categories: Collection[str],
    now: datetime,
) -> bool:
    """Announce an event whose classification was finished while it was unavailable."""
    if (
        not event.is_available
        or not awaits_announcement(classification)
        or classification.status
        not in (ClassificationStatus.COMPLETED, ClassificationStatus.FALLBACK)
    ):
        return False
    existing = await session.scalar(
        select(DomainChange.id).where(
            DomainChange.event_id == event.id,
            DomainChange.notification_type == NotificationType.NEW_EVENT,
        )
    )
    if existing is None:
        classified_at = classification.classified_at
        session.add(
            DomainChange(
                event_id=event.id,
                event_revision=event.revision,
                notification_type=NotificationType.NEW_EVENT,
                old_categories=[],
                new_categories=sorted(categories),
                change_data={
                    "new": True,
                    "classified_at": (
                        classified_at.astimezone(UTC).isoformat()
                        if classified_at is not None
                        else now.isoformat()
                    ),
                },
            )
        )
    classification.result_metadata = {
        **classification.result_metadata,
        "notify_new": False,
    }
    return True


def add_domain_change(
    session: AsyncSession,
    event: Event,
    notification_type: NotificationType,
    change_data: Mapping[str, object],
    categories: Collection[str],
) -> None:
    session.add(
        DomainChange(
            event_id=event.id,
            event_revision=event.revision,
            notification_type=notification_type,
            old_categories=sorted(categories),
            new_categories=sorted(categories),
            change_data=dict(change_data),
        )
    )
