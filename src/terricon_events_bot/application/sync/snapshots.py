"""Event data as it is hashed and compared to find changes."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC

from terricon_events_bot.domain.enums import Locale, TranslationSource
from terricon_events_bot.infrastructure.models import Event, EventLocalization

LocalizationData = dict[str, dict[str, str | None]]


def official_localization_data(rows: Mapping[Locale, EventLocalization]) -> LocalizationData:
    return {
        locale.value: {
            "title": row.title,
            "description": row.description,
            "audience": row.audience,
            "speaker": row.speaker,
            "details_url": row.details_url,
        }
        for locale, row in rows.items()
        if row.translation_source is TranslationSource.OFFICIAL
    }


def important_snapshot(event: Event, localizations: LocalizationData) -> dict[str, object]:
    return {
        "address": event.address,
        "format": event.event_format.value,
        "is_available": event.is_available,
        "registration_url": event.registration_url,
        "starts_at": event.starts_at.astimezone(UTC).isoformat(),
        "state": event.state.value,
        "titles": {
            locale: localization.get("title")
            for locale, localization in sorted(localizations.items())
        },
    }
