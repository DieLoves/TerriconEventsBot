"""Applying the merged records of a cycle to the stored events."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Collection, Mapping
from datetime import datetime
from typing import NamedTuple

from sqlalchemy import ColumnElement, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from terricon_events_bot.application.sync.announcements import (
    add_domain_change,
    awaits_announcement,
    queue_classification,
    release_ready_new_event,
)
from terricon_events_bot.application.sync.merging import COMMON_FIELDS, MergedEvent
from terricon_events_bot.application.sync.snapshots import (
    important_snapshot,
    official_localization_data,
)
from terricon_events_bot.domain.enums import (
    EventState,
    Locale,
    NotificationType,
    TranslationSource,
)
from terricon_events_bot.domain.event_changes import (
    canonical_hash,
    important_hash,
    semantic_hash,
    structured_diff,
)
from terricon_events_bot.domain.events import SourceEvent, SourceEventLocalization
from terricon_events_bot.infrastructure.models import (
    Event,
    EventCategory,
    EventClassification,
    EventLocalization,
)


class EventCounts(NamedTuple):
    created: int
    updated: int
    hidden: int


class EventUpdater:
    """One cycle: loads and locks the affected events, then updates or hides them."""

    def __init__(
        self,
        session: AsyncSession,
        *,
        baseline_before: bool,
        today_start: datetime,
        now: datetime,
    ) -> None:
        self._session = session
        # Before the first full synchronization every event is new to the bot, not to users.
        self._baseline_before = baseline_before
        self._today_start = today_start
        self._now = now
        self._events: list[Event] = []
        self._new_source_ids: set[int] = set()
        self._classifications: dict[int, EventClassification] = {}
        self._localizations: dict[int, dict[Locale, EventLocalization]] = defaultdict(dict)
        self._categories: dict[int, list[str]] = defaultdict(list)

    async def apply(
        self,
        merged: Mapping[int, MergedEvent],
        observed: set[int],
        *,
        count_missing: bool,
        held_missing: Collection[int],
    ) -> EventCounts:
        await self._lock_events(set(merged) | observed, include_available=count_missing)
        await self._insert_new_events(merged)
        await self._load_details()

        events_by_source = {event.source_id: event for event in self._events}
        updated = 0
        for source_id, incoming in merged.items():
            updated += await self._update_event(events_by_source[source_id], incoming)
        for event in self._events:
            # Listed by the source, but its record could not be parsed.
            if event.source_id in observed and event.source_id not in merged:
                event.last_seen_at = self._now
                event.missing_streak = 0
        hidden = self._hide_missing(observed | set(held_missing)) if count_missing else 0
        return EventCounts(len(self._new_source_ids), updated, hidden)

    async def _lock_events(self, source_ids: set[int], *, include_available: bool) -> None:
        affected: ColumnElement[bool] = Event.source_id.in_(source_ids)
        if include_available:
            affected = or_(affected, Event.is_available.is_(True))
        # Lock order shared with ClassificationWorker and AdminService: events, then
        # event_classifications, each by ascending ID. FOR NO KEY UPDATE lets other
        # transactions insert rows that reference these events.
        self._events = list(
            (
                await self._session.scalars(
                    select(Event).where(affected).order_by(Event.id).with_for_update(key_share=True)
                )
            ).all()
        )

    async def _insert_new_events(self, merged: Mapping[int, MergedEvent]) -> None:
        self._new_source_ids = set(merged) - {event.source_id for event in self._events}
        for source_id, incoming in merged.items():
            if source_id not in self._new_source_ids:
                continue
            common = incoming.common
            event = Event(
                source_id=source_id,
                source_theme=common.source_theme,
                starts_at=common.starts_at,
                event_format=common.event_format,
                event_languages=list(common.event_languages),
                event_type=common.event_type,
                address=common.address,
                registration_url=common.registration_url,
                recording_url=common.recording_url,
                poster_url=common.poster_url,
                state=EventState.ACTIVE,
                is_available=True,
                missing_streak=0,
                revision=1,
                first_seen_at=self._now,
                last_seen_at=self._now,
            )
            self._session.add(event)
            self._events.append(event)
        await self._session.flush()

    async def _load_details(self) -> None:
        event_ids = [event.id for event in self._events]
        if not event_ids:
            return
        # Locked before localizations and categories are read: the worker writes
        # them while it holds the classification row.
        for classification in (
            await self._session.scalars(
                select(EventClassification)
                .where(EventClassification.event_id.in_(event_ids))
                .order_by(EventClassification.event_id)
                .with_for_update()
            )
        ).all():
            self._classifications[classification.event_id] = classification
        for row in (
            await self._session.scalars(
                select(EventLocalization).where(EventLocalization.event_id.in_(event_ids))
            )
        ).all():
            self._localizations[row.event_id][row.locale] = row
        for event_id, category in (
            await self._session.execute(
                select(EventCategory.event_id, EventCategory.category).where(
                    EventCategory.event_id.in_(event_ids)
                )
            )
        ).all():
            self._categories[event_id].append(category.value)

    async def _update_event(self, event: Event, incoming: MergedEvent) -> bool:
        """Bring one event up to date; return whether an existing event has changed."""
        is_new = event.source_id in self._new_source_ids
        localizations = self._localizations[event.id]
        old_important = important_snapshot(event, official_localization_data(localizations))

        changed = self._update_common_fields(event, incoming.common)
        changed |= self._update_localizations(event.id, incoming.localizations)
        new_semantic_hash = semantic_hash(official_localization_data(localizations))
        semantic_changed = event.semantic_hash != new_semantic_hash
        if semantic_changed:
            await self._delete_outdated_translations(localizations, incoming.localizations)
        self._refresh_translation_links(localizations)

        new_important = important_snapshot(event, official_localization_data(localizations))
        new_important_hash = important_hash(new_important)
        changed |= semantic_changed or event.important_hash != new_important_hash
        event.semantic_hash = new_semantic_hash
        event.important_hash = new_important_hash
        if changed and not is_new:
            event.revision += 1

        classification = self._classifications.get(event.id)
        if classification is None or semantic_changed:
            classification = queue_classification(
                self._session,
                event,
                classification,
                semantic_hash=new_semantic_hash,
                # Events already past their day (archive history of a new
                # source) are stored silently.
                notify_new=(
                    is_new and self._baseline_before and event.starts_at >= self._today_start
                ),
                now=self._now,
            )
            self._classifications[event.id] = classification
        announced = await release_ready_new_event(
            self._session, event, classification, self._categories[event.id], self._now
        )
        if is_new or not changed:
            return False
        important_diff = structured_diff(old_important, new_important)
        if (
            self._baseline_before
            and important_diff
            and not announced
            and not awaits_announcement(classification)
        ):
            add_domain_change(
                self._session,
                event,
                NotificationType.IMPORTANT_CHANGE,
                important_diff,
                self._categories[event.id],
            )
        return True

    def _update_common_fields(self, event: Event, common: SourceEvent) -> bool:
        changed = False
        for field in COMMON_FIELDS:
            value: object = getattr(common, field)
            if field == "event_languages":
                value = list(common.event_languages)
            if getattr(event, field) != value:
                changed = True
                setattr(event, field, value)
        if event.source_theme is not common.source_theme:
            changed = True
            event.source_theme = common.source_theme
        # Display metadata only: filling it for existing events is not a change.
        event.event_type = common.event_type
        if not event.is_available or event.state is EventState.HIDDEN:
            changed = True
            event.is_available = True
            event.state = EventState.ACTIVE
            event.hidden_at = None
        event.missing_streak = 0
        event.last_seen_at = self._now
        return changed

    def _update_localizations(
        self, event_id: int, incoming: Mapping[Locale, SourceEventLocalization]
    ) -> bool:
        rows = self._localizations[event_id]
        changed = False
        for locale, source in incoming.items():
            row = rows.get(locale)
            if row is None:
                row = EventLocalization(
                    event_id=event_id,
                    locale=locale,
                    title=source.title,
                    description=source.description,
                    audience=source.audience,
                    speaker=source.speaker,
                    details_url=source.details_url,
                    translation_source=TranslationSource.OFFICIAL,
                    content_hash=source.content_hash,
                )
                self._session.add(row)
                rows[locale] = row
                changed = True
                continue
            if (
                row.content_hash != source.content_hash
                or row.translation_source is not TranslationSource.OFFICIAL
            ):
                changed = True
            row.title = source.title
            row.description = source.description
            row.audience = source.audience
            row.speaker = source.speaker
            row.details_url = source.details_url
            row.translation_source = TranslationSource.OFFICIAL
            row.content_hash = source.content_hash
        return changed

    async def _delete_outdated_translations(
        self,
        rows: dict[Locale, EventLocalization],
        incoming: Mapping[Locale, SourceEventLocalization],
    ) -> None:
        for locale, row in list(rows.items()):
            if locale not in incoming and row.translation_source is TranslationSource.MACHINE:
                await self._session.delete(row)
                del rows[locale]

    @staticmethod
    def _refresh_translation_links(rows: Mapping[Locale, EventLocalization]) -> None:
        official = [
            row for row in rows.values() if row.translation_source is TranslationSource.OFFICIAL
        ]
        if len(official) != 1:
            return
        for row in rows.values():
            if row.translation_source is TranslationSource.MACHINE:
                row.details_url = official[0].details_url
                row.content_hash = canonical_hash(
                    {
                        "audience": row.audience,
                        "description": row.description,
                        "details_url": row.details_url,
                        "speaker": row.speaker,
                        "title": row.title,
                    }
                )

    def _hide_missing(self, not_missing: set[int]) -> int:
        """Count a miss of every other available event; hide it after the second one."""
        hidden = 0
        for event in self._events:
            if not event.is_available or event.source_id in not_missing:
                continue
            event.missing_streak += 1
            if event.missing_streak < 2:
                continue
            localization_data = official_localization_data(self._localizations[event.id])
            old_important = important_snapshot(event, localization_data)
            event.is_available = False
            event.state = EventState.HIDDEN
            event.hidden_at = self._now
            event.revision += 1
            new_important = important_snapshot(event, localization_data)
            event.important_hash = important_hash(new_important)
            hidden += 1
            if self._baseline_before and not awaits_announcement(
                self._classifications.get(event.id)
            ):
                add_domain_change(
                    self._session,
                    event,
                    NotificationType.CANCELLATION,
                    structured_diff(old_important, new_important),
                    self._categories[event.id],
                )
        return hidden
