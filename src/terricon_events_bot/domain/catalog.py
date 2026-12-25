from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime
from enum import StrEnum

from terricon_events_bot.domain.enums import (
    CategorySlug,
    EventFormat,
    Locale,
    TranslationSource,
)
from terricon_events_bot.domain.event_kinds import PROGRAM_KINDS, EventKind


class CatalogScope(StrEnum):
    """List of the catalog: a section of the main menu with its own filters and page."""

    EVENTS = "e"
    PROGRAMS = "p"
    # Upcoming events the user is going to; has no filters.
    ATTENDING = "m"
    # Everything that matches a query: upcoming events first, then the archive.
    SEARCH = "s"


SEARCH_QUERY_LIMIT = 200


class CatalogSection(StrEnum):
    UPCOMING = "u"
    ARCHIVE = "a"


class CatalogPeriod(StrEnum):
    TODAY = "t"
    DAYS_7 = "7"
    DAYS_30 = "30"
    MONTHS_3 = "3m"
    ALL = "a"


class EventLanguage(StrEnum):
    RU = "ru"
    KZ = "kz"
    EN = "en"


_SECTION_PERIODS = {
    CatalogSection.UPCOMING: frozenset(
        (
            CatalogPeriod.TODAY,
            CatalogPeriod.DAYS_7,
            CatalogPeriod.DAYS_30,
            CatalogPeriod.ALL,
        )
    ),
    CatalogSection.ARCHIVE: frozenset(
        (
            CatalogPeriod.DAYS_30,
            CatalogPeriod.MONTHS_3,
            CatalogPeriod.ALL,
        )
    ),
}


@dataclass(frozen=True, slots=True)
class CatalogFilter:
    section: CatalogSection
    period: CatalogPeriod
    category: CategorySlug | None = None
    event_format: EventFormat | None = None
    language: EventLanguage | None = None
    # Programs are filtered by kind only; events ignore the kind.
    scope: CatalogScope = CatalogScope.EVENTS
    program_kind: EventKind | None = None
    query: str | None = None

    def __post_init__(self) -> None:
        if bool(self.query) is not (self.scope is CatalogScope.SEARCH):
            raise ValueError("A search and only a search has a query")
        if self.period not in _SECTION_PERIODS[self.section]:
            raise ValueError("Catalog period does not belong to the selected section")
        if self.event_format is EventFormat.UNKNOWN:
            raise ValueError("Unknown is not a selectable catalog format")
        if self.program_kind is not None and self.program_kind not in PROGRAM_KINDS:
            raise ValueError("Only program kinds can filter programs")

    @classmethod
    def default(
        cls, section: CatalogSection, scope: CatalogScope = CatalogScope.EVENTS
    ) -> CatalogFilter:
        return cls(section=section, period=CatalogPeriod.ALL, scope=scope)

    @classmethod
    def search(cls, query: str) -> CatalogFilter:
        """Search for what the user typed; a query without any text is an error."""
        normalized = " ".join(query.replace("\x00", " ").split())[:SEARCH_QUERY_LIMIT]
        return cls(
            section=CatalogSection.UPCOMING,
            period=CatalogPeriod.ALL,
            scope=CatalogScope.SEARCH,
            query=normalized,
        )


@dataclass(frozen=True, slots=True)
class CatalogState:
    filters: CatalogFilter
    page: int = 1

    def __post_init__(self) -> None:
        if self.page < 1:
            raise ValueError("Catalog page must be positive")

    def with_filters(self, filters: CatalogFilter) -> CatalogState:
        return replace(self, filters=filters, page=1)

    def to_data(self) -> dict[str, object]:
        return {
            "section": self.filters.section.value,
            "period": self.filters.period.value,
            "category": (
                self.filters.category.value if self.filters.category is not None else None
            ),
            "format": (
                self.filters.event_format.value if self.filters.event_format is not None else None
            ),
            "language": (
                self.filters.language.value if self.filters.language is not None else None
            ),
            "scope": self.filters.scope.value,
            "kind": (
                self.filters.program_kind.value if self.filters.program_kind is not None else None
            ),
            "query": self.filters.query,
            "page": self.page,
        }

    @classmethod
    def from_data(cls, data: object) -> CatalogState:
        if not isinstance(data, dict):
            raise ValueError("Catalog state must be an object")
        section = CatalogSection(data["section"])
        category_value = data.get("category")
        format_value = data.get("format")
        language_value = data.get("language")
        kind_value = data.get("kind")
        page = data.get("page", 1)
        if not isinstance(page, int) or isinstance(page, bool) or page < 1:
            raise ValueError("Catalog page must be positive")
        return cls(
            filters=CatalogFilter(
                section=section,
                period=CatalogPeriod(data["period"]),
                category=CategorySlug(category_value) if category_value is not None else None,
                event_format=EventFormat(format_value) if format_value is not None else None,
                language=EventLanguage(language_value) if language_value is not None else None,
                scope=CatalogScope(data.get("scope", CatalogScope.EVENTS.value)),
                program_kind=EventKind(kind_value) if kind_value is not None else None,
                query=data.get("query"),
            ),
            page=page,
        )


@dataclass(frozen=True, slots=True)
class EventSummary:
    id: int
    title: str
    starts_at: datetime
    event_format: EventFormat
    categories: tuple[CategorySlug, ...]
    translation_source: TranslationSource
    event_type: str | None = None


@dataclass(frozen=True, slots=True)
class EventDetails:
    id: int
    title: str
    description: str | None
    audience: str | None
    speaker: str | None
    details_url: str | None
    starts_at: datetime
    event_format: EventFormat
    event_languages: tuple[str, ...]
    address: str | None
    registration_url: str | None
    recording_url: str | None
    poster_url: str | None
    is_available: bool
    categories: tuple[CategorySlug, ...]
    locale: Locale
    translation_source: TranslationSource
    event_type: str | None = None
    # The day of the event has ended, so the card belongs to the archive.
    is_past: bool = False


@dataclass(frozen=True, slots=True)
class CatalogPage:
    items: tuple[EventSummary, ...]
    page: int
    pages: int
    total: int
    stale: bool
