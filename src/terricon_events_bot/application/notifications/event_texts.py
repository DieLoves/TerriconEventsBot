"""Title and link of an event in the language of a recipient."""

from __future__ import annotations

from typing import Any

from sqlalchemy import Select, and_
from sqlalchemy.orm import aliased

from terricon_events_bot.domain.enums import Locale
from terricon_events_bot.domain.links import normalize_http_url, registration_link
from terricon_events_bot.infrastructure.models import Event, EventLocalization

_RU, _KZ = aliased(EventLocalization), aliased(EventLocalization)


def with_event_texts(statement: Select[Any]) -> Select[Any]:
    """Add what ``event_title`` and ``event_url`` need to a query that reads ``Event``."""
    return (
        statement.add_columns(
            Event.registration_url,
            Event.recording_url,
            _RU.title.label("title_ru"),
            _KZ.title.label("title_kz"),
            _RU.details_url.label("details_url_ru"),
            _KZ.details_url.label("details_url_kz"),
        )
        .outerjoin(_RU, and_(_RU.event_id == Event.id, _RU.locale == Locale.RU))
        .outerjoin(_KZ, and_(_KZ.event_id == Event.id, _KZ.locale == Locale.KZ))
    )


def event_title(row: Any, locale: Locale) -> str:
    titles = {Locale.RU: row.title_ru, Locale.KZ: row.title_kz}
    title: str | None = titles[locale] or row.title_ru or row.title_kz
    return title or f"Event {row.event_id}"


def event_url(row: Any, locale: Locale) -> str | None:
    details = {Locale.RU: row.details_url_ru, Locale.KZ: row.details_url_kz}
    details_url = details[locale] or row.details_url_ru or row.details_url_kz
    return registration_link(row.registration_url, details_url) or normalize_http_url(
        row.recording_url or ""
    )
