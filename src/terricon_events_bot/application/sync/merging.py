"""Merging the records of one cycle, one per locale and theme, into events."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass

from terricon_events_bot.application.sync.alerts import AlertData
from terricon_events_bot.application.sync.cycle import EndpointOutcome
from terricon_events_bot.domain.enums import Locale, SourceTheme
from terricon_events_bot.domain.events import SourceEvent, SourceEventLocalization

_LOCALE_PRIORITY = {Locale.RU: 0, Locale.KZ: 1}
_THEME_PRIORITY = {theme: index for index, theme in enumerate(SourceTheme)}
# Fields that do not depend on the language of the record.
COMMON_FIELDS = (
    "starts_at",
    "event_format",
    "event_languages",
    "address",
    "registration_url",
    "recording_url",
    "poster_url",
)


@dataclass(frozen=True, slots=True)
class MergedEvent:
    common: SourceEvent
    localizations: Mapping[Locale, SourceEventLocalization]


def merge_outcomes(
    outcomes: Iterable[EndpointOutcome],
) -> tuple[dict[int, MergedEvent], dict[str, AlertData]]:
    """Return events by source ID and alerts about records that contradict each other."""
    grouped: dict[int, list[SourceEvent]] = defaultdict(list)
    for outcome in sorted(
        outcomes,
        key=lambda value: (
            _THEME_PRIORITY[value.theme] if value.theme is not None else -1,
            _LOCALE_PRIORITY[value.locale],
        ),
    ):
        if outcome.payload is None:
            continue
        seen: set[tuple[int, Locale]] = set()
        for event in outcome.payload.events:
            duplicate_key = (event.source_id, event.localization.locale)
            if duplicate_key in seen:
                continue
            seen.add(duplicate_key)
            grouped[event.source_id].append(event)

    merged: dict[int, MergedEvent] = {}
    alerts: dict[str, AlertData] = {}
    for source_id, candidates in grouped.items():
        themes = {candidate.source_theme for candidate in candidates}
        chosen_theme = min(themes, key=_THEME_PRIORITY.__getitem__)
        if len(themes) > 1:
            alerts[f"source_theme_collision:{source_id}"] = AlertData(
                kind="source_theme_collision",
                details={
                    "source_id": source_id,
                    "themes": sorted(theme.value for theme in themes),
                },
            )
        same_theme = [item for item in candidates if item.source_theme is chosen_theme]
        same_theme.sort(key=lambda item: _LOCALE_PRIORITY[item.localization.locale])
        common = same_theme[0]
        mismatches = [
            field
            for field in COMMON_FIELDS
            if any(
                getattr(candidate, field) != getattr(common, field) for candidate in same_theme[1:]
            )
        ]
        if mismatches:
            alerts[f"source_common_mismatch:{source_id}"] = AlertData(
                kind="source_common_mismatch",
                details={"source_id": source_id, "fields": sorted(mismatches)},
            )
        merged[source_id] = MergedEvent(
            common=common,
            localizations={
                candidate.localization.locale: candidate.localization for candidate in same_theme
            },
        )
    return merged, alerts
