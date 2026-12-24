from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence
from datetime import datetime
from typing import Any

from sqlalchemy import and_, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import aliased

from terricon_events_bot.application.notifications.changes import visible_changes
from terricon_events_bot.application.notifications.conditions import (
    delivery_is_held,
    event_is_unannounced,
)
from terricon_events_bot.application.notifications.digest import (
    DigestEntry,
    DigestRenderer,
    digest_entry_type,
)
from terricon_events_bot.application.notifications.payload import digest_payload, is_unassembled
from terricon_events_bot.application.notifications.quiet_hours import QuietHours, local_day_start
from terricon_events_bot.domain.enums import DeliveryStatus, Locale, NotificationType
from terricon_events_bot.domain.event_changes import merge_diffs
from terricon_events_bot.domain.links import normalize_http_url, registration_link
from terricon_events_bot.infrastructure.models import (
    DomainChange,
    Event,
    EventLocalization,
    NotificationDelivery,
    NotificationOutbox,
    User,
)


class DigestAssembler:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        renderer: DigestRenderer,
        quiet_hours: QuietHours,
    ) -> None:
        self._session_factory = session_factory
        self._renderer = renderer
        self._quiet_hours = quiet_hours

    async def assemble(self, outbox_id: int, now: datetime) -> bool:
        """Freeze the parts of a claimed batch before its first message.

        Commits on its own, so an interrupted sending resumes with the same parts and
        language. Returns True when nothing is worth sending and the batch was closed.
        """
        async with self._session_factory() as session:
            async with session.begin():
                outbox = await session.get(NotificationOutbox, outbox_id, with_for_update=True)
                if (
                    outbox is None
                    or outbox.status is not DeliveryStatus.PROCESSING
                    or not is_unassembled(outbox.payload)
                ):
                    return False
                locale = (
                    await session.scalars(select(User.locale).where(User.id == outbox.user_id))
                ).one()
                rows = await self._batch_rows(session, outbox_id)
                held_ids = [row.id for row in rows if row.is_held]
                if held_ids:
                    await session.execute(
                        update(NotificationDelivery)
                        .where(NotificationDelivery.id.in_(held_ids))
                        .values(status=DeliveryStatus.PENDING, outbox_id=None)
                    )
                entries = self._digest_entries(
                    [row for row in rows if not row.is_held], locale, now
                )
                shown_ids = [item for entry in entries for item in entry.delivery_ids]
                await session.execute(
                    update(NotificationDelivery)
                    .where(
                        NotificationDelivery.outbox_id == outbox_id,
                        NotificationDelivery.id.not_in(shown_ids),
                    )
                    .values(status=DeliveryStatus.SKIPPED)
                )
                if not entries:
                    outbox.status = DeliveryStatus.SKIPPED
                    outbox.locked_at = None
                    return True
                outbox.payload = digest_payload(locale, self._renderer.render(entries, locale))
                return False

    @staticmethod
    async def _batch_rows(session: AsyncSession, outbox_id: int) -> Sequence[Any]:
        # One statement: the event, its texts and its waiting changes must come from one
        # snapshot, or a sync committing in between would mix two revisions of the event.
        ru, kz = aliased(EventLocalization), aliased(EventLocalization)
        return (
            await session.execute(
                select(
                    NotificationDelivery.id,
                    NotificationDelivery.event_id,
                    NotificationDelivery.notification_type,
                    DomainChange.change_data,
                    Event.starts_at,
                    Event.is_available,
                    Event.registration_url,
                    Event.recording_url,
                    Event.event_type,
                    ru.title.label("title_ru"),
                    kz.title.label("title_kz"),
                    ru.details_url.label("details_url_ru"),
                    kz.details_url.label("details_url_kz"),
                    delivery_is_held().label("is_held"),
                    event_is_unannounced().label("is_unannounced"),
                )
                .join(DomainChange, DomainChange.id == NotificationDelivery.domain_change_id)
                .join(Event, Event.id == NotificationDelivery.event_id)
                .outerjoin(ru, and_(ru.event_id == Event.id, ru.locale == Locale.RU))
                .outerjoin(kz, and_(kz.event_id == Event.id, kz.locale == Locale.KZ))
                .where(NotificationDelivery.outbox_id == outbox_id)
                .order_by(
                    NotificationDelivery.event_id,
                    NotificationDelivery.event_revision,
                    NotificationDelivery.id,
                )
            )
        ).all()

    def _digest_entries(
        self, rows: Sequence[Any], locale: Locale, now: datetime
    ) -> tuple[DigestEntry, ...]:
        """Describe the events of the batch as they are now, without the outdated ones."""
        grouped: dict[int, list[Any]] = defaultdict(list)
        for row in rows:
            grouped[row.event_id].append(row)
        entries: list[DigestEntry] = []
        day_start = local_day_start(now, self._quiet_hours.timezone)
        for event_id, event_rows in grouped.items():
            event = event_rows[0]
            types = {row.notification_type for row in event_rows}
            if event.is_unannounced:
                types.add(NotificationType.NEW_EVENT)
            # A new event is announced with its current data, whatever changed since.
            changes = (
                {}
                if NotificationType.NEW_EVENT in types
                else merge_diffs(row.change_data for row in event_rows)
            )
            entry_type = digest_entry_type(
                types,
                changes,
                is_available=event.is_available,
                starts_at=event.starts_at,
                now=now,
                day_start=day_start,
            )
            if entry_type is None or (
                entry_type is NotificationType.IMPORTANT_CHANGE
                # For example, only the title in the other language was corrected.
                and not visible_changes(changes, locale)
            ):
                continue
            titles = {Locale.RU: event.title_ru, Locale.KZ: event.title_kz}
            title = titles[locale] or event.title_ru or event.title_kz
            details = {Locale.RU: event.details_url_ru, Locale.KZ: event.details_url_kz}
            details_url = details[locale] or event.details_url_ru or event.details_url_kz
            entries.append(
                DigestEntry(
                    event_id=event_id,
                    delivery_ids=tuple(row.id for row in event_rows),
                    notification_type=entry_type,
                    title=title or f"Event {event_id}",
                    starts_at=event.starts_at,
                    url=(
                        registration_link(event.registration_url, details_url)
                        or normalize_http_url(event.recording_url or "")
                    ),
                    event_type=event.event_type,
                    changes=changes,
                )
            )
        return tuple(
            sorted(
                entries,
                key=lambda item: (
                    item.notification_type is not NotificationType.NEW_EVENT,
                    item.starts_at,
                    item.event_id,
                ),
            )
        )
