"""What a change of an event means to one recipient."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime

from terricon_events_bot.domain.enums import EventFormat, Locale


@dataclass(frozen=True, slots=True)
class VisibleChanges:
    """Old and new values to show; ``None`` where there is nothing to show."""

    starts_at: tuple[datetime, datetime] | None = None
    event_format: tuple[EventFormat, EventFormat] | None = None
    address: tuple[str | None, str | None] | None = None
    title: tuple[str, str] | None = None
    registration_url: bool = False
    available_again: bool = False

    def __bool__(self) -> bool:
        return self != VisibleChanges()


def visible_changes(changes: Mapping[str, Mapping[str, object]], locale: Locale) -> VisibleChanges:
    """Pick from the merged changes, see ``merge_diffs``, what the recipient can notice."""
    dates = changes.get("starts_at")
    formats = changes.get("format")
    return VisibleChanges(
        starts_at=((_date(dates["old"]), _date(dates["new"])) if dates is not None else None),
        event_format=(
            (EventFormat(str(formats["old"])), EventFormat(str(formats["new"])))
            if formats is not None
            else None
        ),
        address=_address(changes.get("address")),
        title=_title(changes.get("titles"), locale),
        registration_url="registration_url" in changes,
        available_again=changes.get("is_available", {}).get("new") is True,
    )


def _date(value: object) -> datetime:
    return datetime.fromisoformat(str(value))


def _address(change: Mapping[str, object] | None) -> tuple[str | None, str | None] | None:
    if change is None:
        return None
    old, new = _line(change["old"]), _line(change["new"])
    return None if old == new else (old, new)


def _title(change: Mapping[str, object] | None, locale: Locale) -> tuple[str, str] | None:
    if change is None:
        return None
    old, new = _titles(change["old"]), _titles(change["new"])
    other = Locale.KZ if locale is Locale.RU else Locale.RU
    # The same language on both sides: a translation that appeared is not a new title.
    for language in (locale, other):
        if language in old and language in new:
            pair = old[language], new[language]
            break
    else:
        if not old or not new:
            return None
        pair = next(iter(old.values())), next(iter(new.values()))
    return None if pair[0] == pair[1] else pair


def _titles(value: object) -> dict[str, str]:
    if not isinstance(value, Mapping):
        return {}
    return {
        str(language): title for language, raw in value.items() if (title := _line(raw)) is not None
    }


def _line(value: object) -> str | None:
    return " ".join(str(value).split()) or None if value is not None else None
