from __future__ import annotations

import calendar
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import and_, case, exists, func, literal_column, or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import aliased
from sqlalchemy.sql.elements import ColumnElement

from terricon_events_bot.domain.catalog import (
    CatalogFilter,
    CatalogPage,
    CatalogPeriod,
    CatalogScope,
    CatalogSection,
    CatalogState,
    EventDetails,
    EventSummary,
)
from terricon_events_bot.domain.enums import CategorySlug, EventState, Locale
from terricon_events_bot.domain.event_kinds import PROGRAM_KINDS, source_types
from terricon_events_bot.infrastructure.models import (
    EVENT_TEXT_VECTOR,
    Event,
    EventAttendance,
    EventCategory,
    EventLocalization,
    FsmState,
    SyncState,
)


class CatalogQuery:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        timezone: ZoneInfo,
        page_size: int,
    ) -> None:
        if page_size <= 0:
            raise ValueError("Catalog page size must be positive")
        self._session_factory = session_factory
        self._timezone = timezone
        self._page_size = page_size

    async def list(
        self,
        filters: CatalogFilter,
        locale: Locale,
        page: int,
        *,
        user_id: int | None = None,
        now: datetime | None = None,
    ) -> CatalogPage:
        """Return a page of the list; ``user_id`` is required for a personal one."""
        if page < 1:
            raise ValueError("Catalog page must be positive")
        current = self._normalize_now(now or datetime.now(UTC))
        conditions = self._conditions(filters, current, user_id)
        preferred = aliased(EventLocalization, name="preferred_localization")
        fallback = aliased(EventLocalization, name="fallback_localization")
        fallback_locale = Locale.KZ if locale is Locale.RU else Locale.RU

        async with self._session_factory() as session:
            total = int(
                await session.scalar(select(func.count()).select_from(Event).where(*conditions))
                or 0
            )
            pages = max(1, (total + self._page_size - 1) // self._page_size)
            selected_page = min(page, pages)
            order = self._order(filters, current)
            rows = (
                await session.execute(
                    select(Event, preferred, fallback)
                    .outerjoin(
                        preferred,
                        (preferred.event_id == Event.id) & (preferred.locale == locale),
                    )
                    .outerjoin(
                        fallback,
                        (fallback.event_id == Event.id) & (fallback.locale == fallback_locale),
                    )
                    .where(
                        *conditions,
                        preferred.event_id.is_not(None) | fallback.event_id.is_not(None),
                    )
                    .order_by(*order)
                    .offset((selected_page - 1) * self._page_size)
                    .limit(self._page_size)
                )
            ).all()
            event_ids = [event.id for event, _, _ in rows]
            categories = await self._categories(session, event_ids)
            sync_state = await session.get(SyncState, 1)

        items = tuple(
            EventSummary(
                id=event.id,
                title=(preferred_row or fallback_row).title,
                starts_at=event.starts_at,
                event_format=event.event_format,
                categories=categories[event.id],
                translation_source=(preferred_row or fallback_row).translation_source,
                event_type=event.event_type,
            )
            for event, preferred_row, fallback_row in rows
        )
        stale = bool(
            sync_state is None
            or sync_state.last_full_success_at is None
            or (
                sync_state.last_attempt_at is not None
                and sync_state.last_attempt_at > sync_state.last_full_success_at
            )
        )
        return CatalogPage(
            items=items,
            page=selected_page,
            pages=pages,
            total=total,
            stale=stale,
        )

    async def get(
        self, event_id: int, locale: Locale, *, now: datetime | None = None
    ) -> EventDetails | None:
        if event_id <= 0:
            return None
        current = self._normalize_now(now or datetime.now(UTC))
        preferred = aliased(EventLocalization, name="preferred_localization")
        fallback = aliased(EventLocalization, name="fallback_localization")
        fallback_locale = Locale.KZ if locale is Locale.RU else Locale.RU
        async with self._session_factory() as session:
            row = (
                await session.execute(
                    select(Event, preferred, fallback)
                    .outerjoin(
                        preferred,
                        (preferred.event_id == Event.id) & (preferred.locale == locale),
                    )
                    .outerjoin(
                        fallback,
                        (fallback.event_id == Event.id) & (fallback.locale == fallback_locale),
                    )
                    .where(
                        Event.id == event_id,
                        preferred.event_id.is_not(None) | fallback.event_id.is_not(None),
                    )
                )
            ).one_or_none()
            if row is None:
                return None
            event, preferred_row, fallback_row = row
            localization = preferred_row or fallback_row
            categories = await self._categories(session, [event.id])
        return EventDetails(
            id=event.id,
            title=localization.title,
            description=localization.description,
            audience=localization.audience,
            speaker=localization.speaker,
            details_url=localization.details_url,
            starts_at=event.starts_at,
            event_format=event.event_format,
            event_languages=tuple(event.event_languages),
            address=event.address,
            registration_url=event.registration_url,
            recording_url=event.recording_url,
            poster_url=event.poster_url,
            is_available=event.is_available,
            categories=categories[event.id],
            locale=localization.locale,
            translation_source=localization.translation_source,
            event_type=event.event_type,
            is_past=event.starts_at < self._today_start(current),
        )

    async def adjacent_ids(
        self,
        filters: CatalogFilter,
        event_id: int,
        *,
        user_id: int | None = None,
        now: datetime | None = None,
    ) -> tuple[int | None, int | None] | None:
        if event_id <= 0:
            return None
        current = self._normalize_now(now or datetime.now(UTC))
        order = self._order(filters, current)
        ordered = (
            select(
                Event.id.label("event_id"),
                func.lag(Event.id).over(order_by=order).label("previous_id"),
                func.lead(Event.id).over(order_by=order).label("following_id"),
            )
            .where(*self._conditions(filters, current, user_id))
            .subquery()
        )
        async with self._session_factory() as session:
            row = (
                await session.execute(
                    select(ordered.c.previous_id, ordered.c.following_id).where(
                        ordered.c.event_id == event_id
                    )
                )
            ).one_or_none()
        if row is None:
            return None
        previous_id, following_id = row
        return (
            int(previous_id) if previous_id is not None else None,
            int(following_id) if following_id is not None else None,
        )

    async def locate(
        self,
        filters: CatalogFilter,
        event_id: int,
        *,
        user_id: int | None = None,
        now: datetime | None = None,
    ) -> int | None:
        """Return the list page that shows ``event_id`` under ``filters``."""
        if event_id <= 0:
            return None
        current = self._normalize_now(now or datetime.now(UTC))
        ordered = (
            select(
                Event.id.label("event_id"),
                func.row_number().over(order_by=self._order(filters, current)).label("position"),
            )
            .where(*self._conditions(filters, current, user_id))
            .subquery()
        )
        async with self._session_factory() as session:
            position = await session.scalar(
                select(ordered.c.position).where(ordered.c.event_id == event_id)
            )
        if position is None:
            return None
        return (int(position) - 1) // self._page_size + 1

    def _order(self, filters: CatalogFilter, now: datetime) -> tuple[ColumnElement[Any], ...]:
        if filters.scope is CatalogScope.SEARCH:
            upcoming = Event.starts_at >= self._today_start(now)
            return (
                case((upcoming, 0), else_=1),
                case((upcoming, Event.starts_at)).asc(),
                Event.starts_at.desc(),
                Event.id.asc(),
            )
        if filters.section is CatalogSection.UPCOMING:
            return (Event.starts_at.asc(), Event.id.asc())
        return (Event.starts_at.desc(), Event.id.desc())

    def _conditions(
        self, filters: CatalogFilter, now: datetime, user_id: int | None
    ) -> tuple[ColumnElement[bool], ...]:
        today = now.astimezone(self._timezone).date()
        today_start = self._day_start(today)
        upcoming = and_(
            Event.starts_at >= today_start,
            Event.is_available.is_(True),
            Event.state == EventState.ACTIVE,
        )
        archived = and_(
            Event.starts_at < today_start,
            # Hidden before its start means cancelled: it never became a past event.
            or_(
                Event.state != EventState.HIDDEN,
                Event.hidden_at.is_(None),
                Event.hidden_at >= Event.starts_at,
            ),
        )
        if filters.scope is CatalogScope.SEARCH:
            return (or_(upcoming, archived), self._matches(filters.query or ""))
        conditions: list[ColumnElement[bool]] = []
        if filters.section is CatalogSection.UPCOMING:
            conditions.append(upcoming)
            if filters.period is CatalogPeriod.TODAY:
                conditions.append(Event.starts_at < self._day_start(today + timedelta(days=1)))
            elif filters.period is CatalogPeriod.DAYS_7:
                conditions.append(Event.starts_at < self._day_start(today + timedelta(days=7)))
            elif filters.period is CatalogPeriod.DAYS_30:
                conditions.append(Event.starts_at < self._day_start(today + timedelta(days=30)))
        else:
            conditions.append(archived)
            if filters.period is CatalogPeriod.DAYS_30:
                conditions.append(Event.starts_at >= self._day_start(today - timedelta(days=30)))
            elif filters.period is CatalogPeriod.MONTHS_3:
                conditions.append(
                    Event.starts_at >= self._day_start(self._subtract_months(today, 3))
                )

        conditions.append(
            exists(select(EventLocalization.event_id).where(EventLocalization.event_id == Event.id))
        )
        if filters.scope is CatalogScope.ATTENDING:
            if user_id is None:
                raise ValueError("A personal list needs a user")
            conditions.append(
                exists(
                    select(EventAttendance.event_id).where(
                        EventAttendance.event_id == Event.id,
                        EventAttendance.user_id == user_id,
                    )
                )
            )
            return tuple(conditions)
        program_types = source_types(*PROGRAM_KINDS)
        if filters.scope is CatalogScope.PROGRAMS:
            kinds = (filters.program_kind,) if filters.program_kind is not None else PROGRAM_KINDS
            conditions.append(Event.event_type.in_(source_types(*kinds)))
            return tuple(conditions)
        conditions.append(or_(Event.event_type.is_(None), Event.event_type.not_in(program_types)))
        if filters.category is not None:
            conditions.append(
                exists(
                    select(EventCategory.event_id).where(
                        EventCategory.event_id == Event.id,
                        EventCategory.category == filters.category,
                    )
                )
            )
        if filters.event_format is not None:
            conditions.append(Event.event_format == filters.event_format)
        if filters.language is not None:
            conditions.append(Event.event_languages.contains([filters.language.value]))
        return tuple(conditions)

    @staticmethod
    def _matches(query: str) -> ColumnElement[bool]:
        # Any text is a valid query for this function. Constants, not parameters, in the
        # expression of the index: a prepared statement would not match it otherwise.
        words = func.websearch_to_tsquery(
            literal_column("'russian'"),
            query.translate(str.maketrans("Ёё", "Ее")),  # noqa: RUF001
        )
        return Event.id.in_(
            select(EventLocalization.event_id).where(
                literal_column(EVENT_TEXT_VECTOR).bool_op("@@")(words)
            )
        )

    async def _categories(
        self, session: AsyncSession, event_ids: Sequence[int]
    ) -> dict[int, tuple[CategorySlug, ...]]:
        grouped: dict[int, list[CategorySlug]] = defaultdict(list)
        if event_ids:
            rows = (
                await session.execute(
                    select(EventCategory.event_id, EventCategory.category)
                    .where(EventCategory.event_id.in_(event_ids))
                    .order_by(EventCategory.event_id, EventCategory.category)
                )
            ).all()
            for event_id, category in rows:
                grouped[event_id].append(category)
        return {event_id: tuple(grouped[event_id]) for event_id in event_ids}

    def _today_start(self, now: datetime) -> datetime:
        return self._day_start(now.astimezone(self._timezone).date())

    def _day_start(self, value: date) -> datetime:
        return datetime.combine(value, time.min, self._timezone).astimezone(UTC)

    @staticmethod
    def _subtract_months(value: date, months: int) -> date:
        month_index = value.year * 12 + value.month - 1 - months
        year, zero_based_month = divmod(month_index, 12)
        month = zero_based_month + 1
        return value.replace(
            year=year,
            month=month,
            day=min(value.day, calendar.monthrange(year, month)[1]),
        )

    @staticmethod
    def _normalize_now(value: datetime) -> datetime:
        if value.tzinfo is None:
            raise ValueError("Catalog clock must be timezone-aware")
        return value.astimezone(UTC)


class CatalogStateStore:
    """Per-user state of the list that is open now.

    The filters of «Мероприятия» and «Программы» are parked in the same row while another
    list is open, so moving between the sections keeps them.
    """

    _SCOPE = "catalog"
    _STATE = "filters"
    _PARKED = "parked"
    _KEPT = (CatalogScope.EVENTS, CatalogScope.PROGRAMS)

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory

    async def load(
        self, user_id: int, default_section: CatalogSection = CatalogSection.UPCOMING
    ) -> CatalogState:
        async with self._session_factory() as session:
            row = await session.get(FsmState, (user_id, self._SCOPE))
        if row is None:
            return CatalogState(CatalogFilter.default(default_section))
        return self._parse(row.data, CatalogScope.EVENTS)

    async def switch(self, user_id: int, scope: CatalogScope) -> CatalogState:
        """Open the first page of ``scope`` with the filters it had."""
        async with self._session_factory() as session:
            async with session.begin():
                active, parked = await self._locked(session, user_id)
                target = (
                    active
                    if active.filters.scope is scope
                    else self._parse(parked.get(scope.value), scope)
                )
                if target.filters.scope is not scope:
                    target = CatalogState(CatalogFilter.default(CatalogSection.UPCOMING, scope))
                target = replace(target, page=1)
                await self._upsert(session, user_id, target, active, parked)
        return target

    async def save(self, user_id: int, state: CatalogState) -> None:
        async with self._session_factory() as session:
            async with session.begin():
                active, parked = await self._locked(session, user_id)
                await self._upsert(session, user_id, state, active, parked)

    async def _locked(
        self, session: AsyncSession, user_id: int
    ) -> tuple[CatalogState, dict[str, object]]:
        row = await session.get(FsmState, (user_id, self._SCOPE), with_for_update=True)
        data = row.data if row is not None else {}
        parked = data.get(self._PARKED) if isinstance(data, dict) else None
        if not isinstance(parked, dict):
            parked = {}
        elif "section" in parked:
            # Written by the version that parked a single state.
            parked = {str(parked.get("scope", CatalogScope.EVENTS.value)): parked}
        return self._parse(data, CatalogScope.EVENTS), parked

    async def _upsert(
        self,
        session: AsyncSession,
        user_id: int,
        state: CatalogState,
        replaced: CatalogState,
        parked: dict[str, object],
    ) -> None:
        scope = replaced.filters.scope
        if scope is not state.filters.scope and scope in self._KEPT:
            parked = {**parked, scope.value: replaced.to_data()}
        data: dict[str, object] = {**state.to_data(), self._PARKED: parked}
        statement = pg_insert(FsmState).values(
            user_id=user_id,
            scope=self._SCOPE,
            state=self._STATE,
            data=data,
        )
        await session.execute(
            statement.on_conflict_do_update(
                index_elements=[FsmState.user_id, FsmState.scope],
                set_={"state": self._STATE, "data": data},
            )
        )

    @staticmethod
    def _parse(data: object, scope: CatalogScope) -> CatalogState:
        try:
            return CatalogState.from_data(data)
        except (KeyError, TypeError, ValueError):
            return CatalogState(CatalogFilter.default(CatalogSection.UPCOMING, scope))
