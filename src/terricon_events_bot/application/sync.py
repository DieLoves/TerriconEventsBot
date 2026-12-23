from __future__ import annotations

import asyncio
import hashlib
import logging
from collections import defaultdict
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from decimal import Decimal
from time import monotonic
from typing import Protocol
from zoneinfo import ZoneInfo

from sqlalchemy import ColumnElement, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from terricon_events_bot.domain.enums import (
    ClassificationStatus,
    EventState,
    Locale,
    NotificationType,
    SourceTheme,
    SyncEndpointStatus,
    SyncRunStatus,
    SyncSource,
    SyncTrigger,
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
    AdminAlert,
    DomainChange,
    Event,
    EventCategory,
    EventClassification,
    EventLocalization,
    SyncEndpointState,
    SyncRun,
    SyncRunEndpoint,
    SyncState,
)
from terricon_events_bot.infrastructure.terricon.client import (
    EndpointPayload,
    TerriconRequestError,
)

Clock = Callable[[], datetime]
EndpointKey = tuple[SyncSource, Locale, SourceTheme | None]

_LOCALE_PRIORITY = {Locale.RU: 0, Locale.KZ: 1}
_THEME_PRIORITY = {theme: index for index, theme in enumerate(SourceTheme)}
_DEFAULT_TIMEZONE = ZoneInfo("Asia/Almaty")
_DEFAULT_FALLBACK_ALERT_AFTER = timedelta(hours=24)
_FALLBACK_ALERT = "sync_source_fallback"
MASS_MISSING_ALERT = "source_mass_missing"
_MASS_MISSING_MIN_EVENTS = 5
_MASS_MISSING_MAX_PERCENT = 10
_COMMON_FIELDS = (
    "starts_at",
    "event_format",
    "event_languages",
    "address",
    "registration_url",
    "recording_url",
    "poster_url",
)


def missing_code(source_ids: Collection[int]) -> str:
    """Name a set of missing events, so that a confirmation cannot apply to another set."""
    value = ",".join(str(source_id) for source_id in sorted(source_ids))
    return hashlib.sha256(value.encode()).hexdigest()[:6]


class TerriconSource(Protocol):
    async def fetch_stage(self, locale: Locale) -> EndpointPayload: ...

    async def fetch_detailed(self, locale: Locale, theme: SourceTheme) -> EndpointPayload: ...


@dataclass(frozen=True, slots=True)
class SyncResult:
    status: SyncRunStatus
    successful_endpoints: int
    failed_endpoints: int
    records_seen: int
    created_events: int
    updated_events: int
    hidden_events: int
    baseline_completed: bool


@dataclass(frozen=True, slots=True)
class _EndpointOutcome:
    source: SyncSource
    locale: Locale
    theme: SourceTheme | None
    payload: EndpointPayload | None
    error_code: str | None
    attempts: int

    @property
    def succeeded(self) -> bool:
        return self.payload is not None

    @property
    def key(self) -> str:
        if self.theme is None:
            return f"{self.source.value}:{self.locale.value}"
        return f"{self.locale.value}:{self.theme.value}"


@dataclass(frozen=True, slots=True)
class _Cycle:
    """Requests of one cycle: ``data`` feeds the catalog, ``attempted`` the audit."""

    source: SyncSource
    data: tuple[_EndpointOutcome, ...]
    attempted: tuple[_EndpointOutcome, ...]


@dataclass(frozen=True, slots=True)
class _MergedEvent:
    common: SourceEvent
    localizations: Mapping[Locale, SourceEventLocalization]


@dataclass(frozen=True, slots=True)
class _AlertData:
    kind: str
    details: dict[str, object]


class SyncService:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        source: TerriconSource,
        *,
        clock: Clock = lambda: datetime.now(UTC),
        logger: logging.Logger | None = None,
        timezone: ZoneInfo = _DEFAULT_TIMEZONE,
        fallback_alert_after: timedelta = _DEFAULT_FALLBACK_ALERT_AFTER,
    ) -> None:
        if fallback_alert_after <= timedelta():
            raise ValueError("fallback_alert_after must be positive")
        self._session_factory = session_factory
        self._source = source
        self._clock = clock
        self._logger = logger or logging.getLogger(__name__)
        self._timezone = timezone
        self._fallback_alert_after = fallback_alert_after

    async def run(self, trigger: SyncTrigger) -> SyncResult:
        started = monotonic()
        cycle = await self._fetch_cycle()
        summary: dict[str, object] = {"trigger": trigger.value, "source": cycle.source.value}
        try:
            result = await self._record_cycle(trigger, cycle)
        except Exception as error:
            self._logger.error(
                "Sync finished",
                extra={
                    **summary,
                    "status": SyncRunStatus.FAILED.value,
                    "error_code": type(error).__name__,
                    "duration_seconds": round(monotonic() - started, 1),
                },
            )
            raise
        self._logger.info(
            "Sync finished",
            extra={
                **summary,
                "status": result.status.value,
                "records_seen": result.records_seen,
                "created_events": result.created_events,
                "updated_events": result.updated_events,
                "hidden_events": result.hidden_events,
                "duration_seconds": round(monotonic() - started, 1),
            },
        )
        return result

    async def _record_cycle(self, trigger: SyncTrigger, cycle: _Cycle) -> SyncResult:
        now = self._normalized_now()
        sync_run_id = await self._create_run_audit(trigger, cycle, now)
        try:
            async with self._session_factory() as session:
                async with session.begin():
                    return await self._persist_cycle(session, sync_run_id, cycle, now)
        except Exception as error:
            self._logger.exception(
                "Sync database transaction failed",
                extra={"error_code": type(error).__name__, "sync_run_id": sync_run_id},
            )
            try:
                await self._mark_run_failed(sync_run_id, now)
            except Exception:
                self._logger.exception(
                    "Could not persist sync database failure audit",
                    extra={"error_code": "audit_persist_failed", "sync_run_id": sync_run_id},
                )
            raise

    async def _fetch_cycle(self) -> _Cycle:
        """eventsByStage is primary; getAllEvents replaces it for the whole cycle."""
        stage = tuple(
            await asyncio.gather(*(self._fetch_stage_endpoint(locale) for locale in Locale))
        )
        if all(outcome.succeeded for outcome in stage):
            return _Cycle(SyncSource.STAGE, stage, stage)
        legacy = tuple(
            await asyncio.gather(
                *(self._fetch_endpoint(locale, theme) for locale in Locale for theme in SourceTheme)
            )
        )
        return _Cycle(SyncSource.LEGACY, legacy, stage + legacy)

    async def _create_run_audit(
        self,
        trigger: SyncTrigger,
        cycle: _Cycle,
        now: datetime,
    ) -> int:
        successful = [outcome for outcome in cycle.data if outcome.succeeded]
        failed = [outcome for outcome in cycle.data if not outcome.succeeded]
        records_seen = sum(
            len(outcome.payload.events) + outcome.payload.invalid_records
            for outcome in successful
            if outcome.payload is not None
        )
        async with self._session_factory() as session:
            async with session.begin():
                baseline_completed_at = await session.scalar(
                    select(SyncState.baseline_completed_at).where(SyncState.id == 1)
                )
                sync_run = SyncRun(
                    trigger=trigger,
                    source=cycle.source,
                    status=SyncRunStatus.RUNNING,
                    is_baseline=baseline_completed_at is None,
                    successful_endpoints=len(successful),
                    failed_endpoints=len(failed),
                    records_seen=records_seen,
                    error_summary={
                        outcome.key: outcome.error_code
                        for outcome in cycle.attempted
                        if not outcome.succeeded
                    },
                    started_at=now,
                )
                session.add(sync_run)
                await session.flush()
                return sync_run.id

    async def _mark_run_failed(self, sync_run_id: int, now: datetime) -> None:
        async with self._session_factory() as session:
            async with session.begin():
                sync_run = await session.get(SyncRun, sync_run_id, with_for_update=True)
                if sync_run is None:
                    return
                sync_run.status = SyncRunStatus.FAILED
                sync_run.finished_at = now
                sync_run.error_summary = {
                    **sync_run.error_summary,
                    "database": "transaction_failed",
                }

    async def _fetch_stage_endpoint(self, locale: Locale) -> _EndpointOutcome:
        try:
            payload = await self._source.fetch_stage(locale)
        except TerriconRequestError as error:
            self._logger.warning(
                "Terricon eventsByStage failed after retries",
                extra={
                    "attempts": error.attempts,
                    "error_code": error.code,
                    "locale": locale.value,
                },
            )
            return _EndpointOutcome(
                SyncSource.STAGE, locale, None, None, error.code, error.attempts
            )
        except Exception as error:
            self._logger.exception(
                "Unexpected Terricon eventsByStage failure",
                extra={"error_code": type(error).__name__, "locale": locale.value},
            )
            return _EndpointOutcome(SyncSource.STAGE, locale, None, None, "unexpected_error", 1)
        return _EndpointOutcome(SyncSource.STAGE, locale, None, payload, None, payload.attempts)

    async def _fetch_endpoint(self, locale: Locale, theme: SourceTheme) -> _EndpointOutcome:
        try:
            payload = await self._source.fetch_detailed(locale, theme)
        except TerriconRequestError as error:
            self._logger.warning(
                "Terricon endpoint failed after retries",
                extra={
                    "attempts": error.attempts,
                    "error_code": error.code,
                    "locale": locale.value,
                    "source_theme": theme.value,
                },
            )
            return _EndpointOutcome(
                SyncSource.LEGACY, locale, theme, None, error.code, error.attempts
            )
        except Exception as error:
            self._logger.exception(
                "Unexpected Terricon endpoint failure",
                extra={
                    "error_code": type(error).__name__,
                    "locale": locale.value,
                    "source_theme": theme.value,
                },
            )
            return _EndpointOutcome(SyncSource.LEGACY, locale, theme, None, "unexpected_error", 1)
        return _EndpointOutcome(SyncSource.LEGACY, locale, theme, payload, None, payload.attempts)

    def _normalized_now(self) -> datetime:
        value = self._clock()
        if value.tzinfo is None:
            raise ValueError("SyncService clock must return a timezone-aware datetime")
        return value.astimezone(UTC)

    async def _persist_cycle(
        self,
        session: AsyncSession,
        sync_run_id: int,
        cycle: _Cycle,
        now: datetime,
    ) -> SyncResult:
        successful = [outcome for outcome in cycle.data if outcome.succeeded]
        failed = [outcome for outcome in cycle.data if not outcome.succeeded]
        status = (
            SyncRunStatus.SUCCEEDED
            if not failed
            else SyncRunStatus.PARTIAL
            if successful
            else SyncRunStatus.FAILED
        )
        records_seen = sum(
            len(outcome.payload.events) + outcome.payload.invalid_records
            for outcome in successful
            if outcome.payload is not None
        )

        sync_state = await session.get(SyncState, 1, with_for_update=True)
        if sync_state is None:
            sync_state = SyncState(id=1)
            session.add(sync_state)
            await session.flush()
        baseline_before = sync_state.baseline_completed_at is not None
        sync_run = await session.get(SyncRun, sync_run_id, with_for_update=True)
        if sync_run is None:
            raise RuntimeError("Sync run audit row disappeared")
        sync_run.status = status
        sync_run.is_baseline = not baseline_before
        sync_run.finished_at = now

        alerts: dict[str, _AlertData] = {}
        resolved_alerts: set[str] = set()
        await self._update_endpoint_tracking(
            session, sync_run.id, cycle, now, alerts, resolved_alerts
        )
        await self._track_source(session, sync_state, cycle, now, alerts, resolved_alerts)

        merged, merge_alerts = self._merge_successful_payloads(successful)
        alerts.update(merge_alerts)
        full_success = status is SyncRunStatus.SUCCEEDED
        if full_success:
            resolved_kinds = ["source_common_mismatch", "source_theme_collision"]
            if cycle.source is SyncSource.STAGE:
                # Fresh primary data supersedes failures of the fallback endpoints.
                resolved_kinds.append("sync_endpoint_failure")
            resolved_alerts.update(
                (
                    await session.scalars(
                        select(AdminAlert.fingerprint).where(
                            AdminAlert.kind.in_(resolved_kinds),
                            AdminAlert.resolved_at.is_(None),
                        )
                    )
                ).all()
            )
        observed_all: set[int] = set()
        for outcome in successful:
            payload = outcome.payload
            if payload is None:  # pragma: no cover - filtered by succeeded
                raise RuntimeError("Successful endpoint has no payload")
            observed_all.update(payload.observed_source_ids)

        # Only a complete eventsByStage cycle lists every event. getAllEvents lacks
        # programs, so absence during a fallback must not count towards hiding.
        count_missing = full_success and cycle.source is SyncSource.STAGE
        held_missing: frozenset[int] = frozenset()
        if count_missing:
            held_missing = await self._hold_mass_missing(
                session, sync_state, observed_all, alerts, resolved_alerts
            )
        else:
            self._release_listed_missing(sync_state, observed_all, alerts, resolved_alerts)
        created, updated_events, hidden = await self._merge_events(
            session,
            merged,
            observed_all,
            count_missing,
            held_missing,
            baseline_before,
            now,
        )
        await self._prune_confirmed_missing(session, sync_state, observed_all)

        baseline_completed = full_success and not baseline_before
        sync_state.last_attempt_at = now
        if full_success:
            sync_state.last_full_success_at = now
            if sync_state.baseline_completed_at is None:
                sync_state.baseline_completed_at = now

        resolved_alerts.difference_update(alerts)
        await self._apply_alerts(session, alerts, resolved_alerts, now)
        return SyncResult(
            status=status,
            successful_endpoints=len(successful),
            failed_endpoints=len(failed),
            records_seen=records_seen,
            created_events=created,
            updated_events=updated_events,
            hidden_events=hidden,
            baseline_completed=baseline_completed,
        )

    async def _track_source(
        self,
        session: AsyncSession,
        sync_state: SyncState,
        cycle: _Cycle,
        now: datetime,
        alerts: dict[str, _AlertData],
        resolved_alerts: set[str],
    ) -> None:
        if cycle.source is SyncSource.STAGE:
            sync_state.fallback_since = None
            resolved_alerts.add(_FALLBACK_ALERT)
            return
        if sync_state.fallback_since is None:
            sync_state.fallback_since = now
        if now - sync_state.fallback_since >= self._fallback_alert_after:
            alerts[_FALLBACK_ALERT] = _AlertData(
                kind=_FALLBACK_ALERT,
                details={
                    "since": sync_state.fallback_since.astimezone(UTC).isoformat(),
                    "stage_errors": {
                        outcome.key: outcome.error_code
                        for outcome in cycle.attempted
                        if outcome.source is SyncSource.STAGE and not outcome.succeeded
                    },
                },
            )

    async def _hold_mass_missing(
        self,
        session: AsyncSession,
        sync_state: SyncState,
        observed_all: set[int],
        alerts: dict[str, _AlertData],
        resolved_alerts: set[str],
    ) -> frozenset[int]:
        """Return missing events that must not be counted: the response looks incomplete."""
        available = await session.scalar(
            select(func.count()).select_from(Event).where(Event.is_available.is_(True))
        )
        unconfirmed = (
            await session.scalars(
                select(Event.source_id)
                .where(
                    Event.is_available.is_(True),
                    Event.source_id.not_in(observed_all | set(sync_state.confirmed_missing_ids)),
                )
                .order_by(Event.source_id)
            )
        ).all()
        if (
            len(unconfirmed) < _MASS_MISSING_MIN_EVENTS
            or len(unconfirmed) * 100 <= (available or 0) * _MASS_MISSING_MAX_PERCENT
        ):
            unconfirmed = []
        self._set_suspected_missing(sync_state, unconfirmed, alerts, resolved_alerts)
        return frozenset(unconfirmed)

    @classmethod
    def _release_listed_missing(
        cls,
        sync_state: SyncState,
        observed_all: set[int],
        alerts: dict[str, _AlertData],
        resolved_alerts: set[str],
    ) -> None:
        """A suspected event listed by the fallback is not missing any more."""
        suspected = sync_state.suspected_missing_ids
        remaining = [source_id for source_id in suspected if source_id not in observed_all]
        if len(remaining) < len(suspected):
            cls._set_suspected_missing(sync_state, remaining, alerts, resolved_alerts)

    @staticmethod
    def _set_suspected_missing(
        sync_state: SyncState,
        source_ids: Collection[int],
        alerts: dict[str, _AlertData],
        resolved_alerts: set[str],
    ) -> None:
        sync_state.suspected_missing_ids = list(source_ids)
        if not source_ids:
            resolved_alerts.add(MASS_MISSING_ALERT)
            return
        alerts[MASS_MISSING_ALERT] = _AlertData(
            kind=MASS_MISSING_ALERT,
            details={"affected": len(source_ids), "code": missing_code(source_ids)},
        )

    @staticmethod
    async def _prune_confirmed_missing(
        session: AsyncSession, sync_state: SyncState, observed_all: set[int]
    ) -> None:
        """A confirmation lasts until its event is hidden or listed by either source."""
        if not sync_state.confirmed_missing_ids:
            return
        await session.flush()
        sync_state.confirmed_missing_ids = list(
            (
                await session.scalars(
                    select(Event.source_id)
                    .where(
                        Event.is_available.is_(True),
                        Event.source_id.in_(sync_state.confirmed_missing_ids),
                        Event.source_id.not_in(observed_all),
                    )
                    .order_by(Event.source_id)
                )
            ).all()
        )

    async def _update_endpoint_tracking(
        self,
        session: AsyncSession,
        sync_run_id: int,
        cycle: _Cycle,
        now: datetime,
        alerts: dict[str, _AlertData],
        resolved_alerts: set[str],
    ) -> None:
        states = {
            (state.source, state.locale, state.source_theme): state
            for state in (await session.scalars(select(SyncEndpointState))).all()
        }
        for outcome in cycle.attempted:
            key = (outcome.source, outcome.locale, outcome.theme)
            state = states.get(key)
            if state is None:
                state = SyncEndpointState(
                    source=outcome.source,
                    locale=outcome.locale,
                    source_theme=outcome.theme,
                    consecutive_failures=0,
                )
                session.add(state)
                states[key] = state
            state.last_attempt_at = now
            fingerprint = f"sync_endpoint:{outcome.key}"
            if outcome.succeeded:
                if outcome.payload is None:  # pragma: no cover - narrowed by succeeded
                    raise RuntimeError("Successful endpoint has no payload")
                state.last_status = SyncEndpointStatus.SUCCEEDED
                state.consecutive_failures = 0
                state.last_success_at = now
                state.last_error_code = None
                endpoint_status = SyncEndpointStatus.SUCCEEDED
                records_seen = len(outcome.payload.events) + outcome.payload.invalid_records
                resolved_alerts.add(fingerprint)
            else:
                state.last_status = SyncEndpointStatus.FAILED
                state.consecutive_failures += 1
                state.last_error_code = outcome.error_code
                endpoint_status = SyncEndpointStatus.FAILED
                records_seen = 0
                # A failing primary endpoint is covered by the fallback; only its
                # prolonged use is reported (see _track_source).
                if outcome.source is SyncSource.LEGACY:
                    alerts[fingerprint] = _AlertData(
                        kind="sync_endpoint_failure",
                        details={
                            "error_code": outcome.error_code,
                            "locale": outcome.locale.value,
                            "source_theme": outcome.theme.value
                            if outcome.theme is not None
                            else None,
                        },
                    )
            session.add(
                SyncRunEndpoint(
                    sync_run_id=sync_run_id,
                    source=outcome.source,
                    locale=outcome.locale,
                    source_theme=outcome.theme,
                    status=endpoint_status,
                    attempts=outcome.attempts,
                    records_seen=records_seen,
                    error_code=outcome.error_code,
                    error_details={},
                    started_at=now,
                    finished_at=now,
                )
            )

    def _merge_successful_payloads(
        self, outcomes: list[_EndpointOutcome]
    ) -> tuple[dict[int, _MergedEvent], dict[str, _AlertData]]:
        grouped: dict[int, list[SourceEvent]] = defaultdict(list)
        for outcome in sorted(
            outcomes,
            key=lambda value: (
                _THEME_PRIORITY[value.theme] if value.theme is not None else -1,
                _LOCALE_PRIORITY[value.locale],
            ),
        ):
            if outcome.payload is None:  # pragma: no cover - successful outcomes only
                raise RuntimeError("Successful endpoint has no payload")
            grouped_events: set[tuple[int, Locale]] = set()
            for event in outcome.payload.events:
                duplicate_key = (event.source_id, event.localization.locale)
                if duplicate_key in grouped_events:
                    continue
                grouped_events.add(duplicate_key)
                grouped[event.source_id].append(event)

        merged: dict[int, _MergedEvent] = {}
        alerts: dict[str, _AlertData] = {}
        for source_id, candidates in grouped.items():
            themes = {candidate.source_theme for candidate in candidates}
            chosen_theme = min(themes, key=_THEME_PRIORITY.__getitem__)
            if len(themes) > 1:
                alerts[f"source_theme_collision:{source_id}"] = _AlertData(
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
                for field in _COMMON_FIELDS
                if any(
                    getattr(candidate, field) != getattr(common, field)
                    for candidate in same_theme[1:]
                )
            ]
            if mismatches:
                alerts[f"source_common_mismatch:{source_id}"] = _AlertData(
                    kind="source_common_mismatch",
                    details={"source_id": source_id, "fields": sorted(mismatches)},
                )
            localizations = {
                candidate.localization.locale: candidate.localization for candidate in same_theme
            }
            merged[source_id] = _MergedEvent(common=common, localizations=localizations)
        return merged, alerts

    async def _merge_events(
        self,
        session: AsyncSession,
        merged: Mapping[int, _MergedEvent],
        observed_all: set[int],
        count_missing: bool,
        held_missing: frozenset[int],
        baseline_before: bool,
        now: datetime,
    ) -> tuple[int, int, int]:
        relevant_ids = set(merged) | observed_all
        affected: ColumnElement[bool] = Event.source_id.in_(relevant_ids)
        if count_missing:
            affected = or_(affected, Event.is_available.is_(True))
        # Lock order shared with ClassificationWorker and AdminService: events, then
        # event_classifications, each by ascending ID. FOR NO KEY UPDATE lets other
        # transactions insert rows that reference these events.
        db_events = list(
            (
                await session.scalars(
                    select(Event).where(affected).order_by(Event.id).with_for_update(key_share=True)
                )
            ).all()
        )
        events_by_source = {event.source_id: event for event in db_events}
        new_source_ids: set[int] = set()
        for source_id, incoming in merged.items():
            if source_id in events_by_source:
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
                first_seen_at=now,
                last_seen_at=now,
            )
            session.add(event)
            events_by_source[source_id] = event
            db_events.append(event)
            new_source_ids.add(source_id)
        await session.flush()

        event_ids = [event.id for event in db_events]
        classifications: dict[int, EventClassification] = {}
        if event_ids:
            # Locked before localizations and categories are read: the worker writes
            # them while it holds the classification row.
            classifications = {
                classification.event_id: classification
                for classification in (
                    await session.scalars(
                        select(EventClassification)
                        .where(EventClassification.event_id.in_(event_ids))
                        .order_by(EventClassification.event_id)
                        .with_for_update()
                    )
                ).all()
            }
        localization_rows = (
            (
                await session.scalars(
                    select(EventLocalization).where(EventLocalization.event_id.in_(event_ids))
                )
            ).all()
            if event_ids
            else []
        )
        localizations: dict[int, dict[Locale, EventLocalization]] = defaultdict(dict)
        for row in localization_rows:
            localizations[row.event_id][row.locale] = row
        categories: dict[int, list[str]] = defaultdict(list)
        if event_ids:
            category_rows = (
                await session.execute(
                    select(EventCategory.event_id, EventCategory.category).where(
                        EventCategory.event_id.in_(event_ids)
                    )
                )
            ).all()
            for event_id, category in category_rows:
                categories[event_id].append(category.value)

        created = len(new_source_ids)
        updated_events = 0
        hidden = 0
        today_start = datetime.combine(
            now.astimezone(self._timezone).date(), time.min, self._timezone
        ).astimezone(UTC)
        for source_id, incoming in merged.items():
            event = events_by_source[source_id]
            is_new = source_id in new_source_ids
            old_localization_data = self._official_localization_data(localizations[event.id])
            old_important = self._important_snapshot(event, old_localization_data)
            material_changed = False

            for field in _COMMON_FIELDS:
                new_value: object = getattr(incoming.common, field)
                if field == "event_languages":
                    new_value = list(incoming.common.event_languages)
                if getattr(event, field) != new_value:
                    material_changed = True
                    setattr(event, field, new_value)
            if event.source_theme is not incoming.common.source_theme:
                material_changed = True
                event.source_theme = incoming.common.source_theme
            # Display metadata only: filling it for existing events is not a change.
            event.event_type = incoming.common.event_type
            if not event.is_available or event.state is EventState.HIDDEN:
                material_changed = True
                event.is_available = True
                event.state = EventState.ACTIVE
                event.hidden_at = None
            event.missing_streak = 0
            event.last_seen_at = now

            for locale, source_localization in incoming.localizations.items():
                localization = localizations[event.id].get(locale)
                if localization is None:
                    localization = EventLocalization(
                        event_id=event.id,
                        locale=locale,
                        title=source_localization.title,
                        description=source_localization.description,
                        audience=source_localization.audience,
                        speaker=source_localization.speaker,
                        details_url=source_localization.details_url,
                        translation_source=TranslationSource.OFFICIAL,
                        content_hash=source_localization.content_hash,
                    )
                    session.add(localization)
                    localizations[event.id][locale] = localization
                    material_changed = True
                else:
                    if (
                        localization.content_hash != source_localization.content_hash
                        or localization.translation_source is not TranslationSource.OFFICIAL
                    ):
                        material_changed = True
                    localization.title = source_localization.title
                    localization.description = source_localization.description
                    localization.audience = source_localization.audience
                    localization.speaker = source_localization.speaker
                    localization.details_url = source_localization.details_url
                    localization.translation_source = TranslationSource.OFFICIAL
                    localization.content_hash = source_localization.content_hash

            new_semantic_hash = semantic_hash(
                self._official_localization_data(localizations[event.id])
            )
            semantic_changed = event.semantic_hash != new_semantic_hash
            if semantic_changed:
                for locale, localization in list(localizations[event.id].items()):
                    if (
                        locale not in incoming.localizations
                        and localization.translation_source is TranslationSource.MACHINE
                    ):
                        await session.delete(localization)
                        del localizations[event.id][locale]

            official_rows = [
                localization
                for localization in localizations[event.id].values()
                if localization.translation_source is TranslationSource.OFFICIAL
            ]
            if len(official_rows) == 1:
                source_details_url = official_rows[0].details_url
                for localization in localizations[event.id].values():
                    if localization.translation_source is TranslationSource.MACHINE:
                        localization.details_url = source_details_url
                        localization.content_hash = canonical_hash(
                            {
                                "audience": localization.audience,
                                "description": localization.description,
                                "details_url": localization.details_url,
                                "speaker": localization.speaker,
                                "title": localization.title,
                            }
                        )

            new_localization_data = self._official_localization_data(localizations[event.id])
            new_important = self._important_snapshot(event, new_localization_data)
            new_important_hash = important_hash(new_important)
            if (
                event.semantic_hash != new_semantic_hash
                or event.important_hash != new_important_hash
            ):
                material_changed = True
            event.semantic_hash = new_semantic_hash
            event.important_hash = new_important_hash

            classification = classifications.get(event.id)
            if not is_new and material_changed:
                event.revision += 1
                updated_events += 1
            if classification is None or semantic_changed:
                classification = self._queue_classification(
                    session,
                    event,
                    classification,
                    semantic_hash_value=new_semantic_hash,
                    # Events already past their day (archive history of a new
                    # source) are stored silently.
                    notify_new=is_new and baseline_before and event.starts_at >= today_start,
                    now=now,
                )
                classifications[event.id] = classification

            released_new = False
            if classification is not None:
                released_new = await self._release_ready_new_event(
                    session,
                    event,
                    classification,
                    categories[event.id],
                    now,
                )
            if is_new:
                continue
            if material_changed:
                important_diff = structured_diff(old_important, new_important)
                awaiting_new = bool(
                    classification is not None and classification.result_metadata.get("notify_new")
                )
                if baseline_before and important_diff and not awaiting_new and not released_new:
                    self._add_domain_change(
                        session,
                        event,
                        NotificationType.IMPORTANT_CHANGE,
                        important_diff,
                        categories[event.id],
                    )

        for event in db_events:
            if event.source_id in observed_all and event.source_id not in merged:
                event.last_seen_at = now
                event.missing_streak = 0

        for event in db_events:
            if not count_missing or not event.is_available:
                continue
            if event.source_id in observed_all or event.source_id in held_missing:
                continue
            event.missing_streak += 1
            if event.missing_streak < 2:
                continue
            old_localization_data = self._official_localization_data(localizations[event.id])
            old_important = self._important_snapshot(event, old_localization_data)
            event.is_available = False
            event.state = EventState.HIDDEN
            event.hidden_at = now
            event.revision += 1
            new_important = self._important_snapshot(event, old_localization_data)
            event.important_hash = important_hash(new_important)
            hidden += 1
            classification = classifications.get(event.id)
            awaiting_new = bool(
                classification is not None and classification.result_metadata.get("notify_new")
            )
            if baseline_before and not awaiting_new:
                self._add_domain_change(
                    session,
                    event,
                    NotificationType.CANCELLATION,
                    structured_diff(old_important, new_important),
                    categories[event.id],
                )
        return created, updated_events, hidden

    @staticmethod
    async def _release_ready_new_event(
        session: AsyncSession,
        event: Event,
        classification: EventClassification,
        categories: list[str],
        now: datetime,
    ) -> bool:
        if (
            not event.is_available
            or not classification.result_metadata.get("notify_new")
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

    @staticmethod
    def _queue_classification(
        session: AsyncSession,
        event: Event,
        classification: EventClassification | None,
        *,
        semantic_hash_value: str,
        notify_new: bool,
        now: datetime,
    ) -> EventClassification:
        preserved_notify_new = notify_new
        if classification is not None:
            preserved_notify_new = preserved_notify_new or bool(
                classification.result_metadata.get("notify_new")
            )
        metadata: dict[str, object] = {
            "notify_new": preserved_notify_new,
            "queued_revision": event.revision,
        }
        if classification is None:
            classification = EventClassification(
                event_id=event.id,
                status=ClassificationStatus.PENDING,
                semantic_hash=semantic_hash_value,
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
        classification.semantic_hash = semantic_hash_value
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

    @staticmethod
    def _localization_data(
        rows: Mapping[Locale, EventLocalization],
    ) -> dict[str, dict[str, str | None]]:
        return {
            locale.value: {
                "title": row.title,
                "description": row.description,
                "audience": row.audience,
                "speaker": row.speaker,
                "details_url": row.details_url,
            }
            for locale, row in rows.items()
        }

    @staticmethod
    def _official_localization_data(
        rows: Mapping[Locale, EventLocalization],
    ) -> dict[str, dict[str, str | None]]:
        return SyncService._localization_data(
            {
                locale: row
                for locale, row in rows.items()
                if row.translation_source is TranslationSource.OFFICIAL
            }
        )

    @staticmethod
    def _important_snapshot(
        event: Event, localizations: Mapping[str, Mapping[str, str | None]]
    ) -> dict[str, object]:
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

    @staticmethod
    def _add_domain_change(
        session: AsyncSession,
        event: Event,
        notification_type: NotificationType,
        change_data: Mapping[str, object],
        categories: list[str],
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

    async def _apply_alerts(
        self,
        session: AsyncSession,
        alerts: Mapping[str, _AlertData],
        resolved_alerts: set[str],
        now: datetime,
    ) -> None:
        if resolved_alerts:
            await session.execute(
                update(AdminAlert)
                .where(
                    AdminAlert.fingerprint.in_(resolved_alerts),
                    AdminAlert.resolved_at.is_(None),
                )
                .values(resolved_at=now, last_seen_at=now)
            )
        if not alerts:
            return
        existing = {
            alert.fingerprint: alert
            for alert in (
                await session.scalars(
                    select(AdminAlert).where(
                        AdminAlert.fingerprint.in_(alerts),
                        AdminAlert.resolved_at.is_(None),
                    )
                )
            ).all()
        }
        for fingerprint, alert_data in alerts.items():
            alert = existing.get(fingerprint)
            if alert is None:
                session.add(
                    AdminAlert(
                        kind=alert_data.kind,
                        fingerprint=fingerprint,
                        details=alert_data.details,
                        occurrence_count=1,
                        first_seen_at=now,
                        last_seen_at=now,
                    )
                )
            else:
                # The admin gets one message per episode: a newer last_seen_at would make
                # AdminAlertService send the alert again.
                alert.details = alert_data.details
                alert.occurrence_count += 1
