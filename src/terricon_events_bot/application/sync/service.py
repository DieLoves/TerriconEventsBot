from __future__ import annotations

import logging
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from time import monotonic
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from terricon_events_bot.application.clock import as_utc
from terricon_events_bot.application.sync.alerts import CycleAlerts
from terricon_events_bot.application.sync.cycle import Cycle, TerriconSource, fetch_cycle
from terricon_events_bot.application.sync.events import EventCounts, EventUpdater
from terricon_events_bot.application.sync.merging import MergedEvent, merge_outcomes
from terricon_events_bot.application.sync.missing import (
    hold_mass_missing,
    prune_confirmed_missing,
    release_listed_missing,
)
from terricon_events_bot.application.sync.tracking import (
    ENDPOINT_FAILURE_ALERT,
    track_endpoints,
    track_fallback,
)
from terricon_events_bot.domain.enums import SyncRunStatus, SyncSource, SyncTrigger
from terricon_events_bot.infrastructure.models import AdminAlert, SyncRun, SyncState

_DEFAULT_TIMEZONE = ZoneInfo("Asia/Almaty")
_DEFAULT_FALLBACK_ALERT_AFTER = timedelta(hours=24)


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


class SyncService:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        source: TerriconSource,
        *,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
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
        cycle = await fetch_cycle(self._source, self._logger)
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

    async def _record_cycle(self, trigger: SyncTrigger, cycle: Cycle) -> SyncResult:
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

    async def _create_run_audit(self, trigger: SyncTrigger, cycle: Cycle, now: datetime) -> int:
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
                    successful_endpoints=cycle.successful_endpoints,
                    failed_endpoints=cycle.failed_endpoints,
                    records_seen=cycle.records_seen,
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

    async def _persist_cycle(
        self, session: AsyncSession, sync_run_id: int, cycle: Cycle, now: datetime
    ) -> SyncResult:
        sync_state = await session.get(SyncState, 1, with_for_update=True)
        if sync_state is None:
            sync_state = SyncState(id=1)
            session.add(sync_state)
            await session.flush()
        baseline_before = sync_state.baseline_completed_at is not None
        sync_run = await session.get(SyncRun, sync_run_id, with_for_update=True)
        if sync_run is None:
            raise RuntimeError("Sync run audit row disappeared")
        sync_run.status = cycle.status
        sync_run.is_baseline = not baseline_before
        sync_run.finished_at = now

        alerts = CycleAlerts()
        await track_endpoints(session, sync_run.id, cycle, now, alerts)
        track_fallback(sync_state, cycle, now, self._fallback_alert_after, alerts)
        merged, merge_alerts = merge_outcomes(cycle.data)
        alerts.raised.update(merge_alerts)
        full_success = cycle.status is SyncRunStatus.SUCCEEDED
        if full_success:
            alerts.resolved.update(await self._outdated_alerts(session, cycle.source))

        # Only a complete eventsByStage cycle lists every event. getAllEvents lacks
        # programs, so absence during a fallback must not count towards hiding.
        observed = cycle.observed_source_ids
        count_missing = full_success and cycle.source is SyncSource.STAGE
        held_missing: frozenset[int] = frozenset()
        if count_missing:
            held_missing = await hold_mass_missing(session, sync_state, observed, alerts)
        else:
            release_listed_missing(sync_state, observed, alerts)
        counts = await self._merge_events(
            session,
            merged,
            observed,
            count_missing=count_missing,
            held_missing=held_missing,
            baseline_before=baseline_before,
            now=now,
        )
        await prune_confirmed_missing(session, sync_state, observed)

        sync_state.last_attempt_at = now
        if full_success:
            sync_state.last_full_success_at = now
            if sync_state.baseline_completed_at is None:
                sync_state.baseline_completed_at = now
        await alerts.save(session, now)
        return SyncResult(
            status=cycle.status,
            successful_endpoints=cycle.successful_endpoints,
            failed_endpoints=cycle.failed_endpoints,
            records_seen=cycle.records_seen,
            created_events=counts.created,
            updated_events=counts.updated,
            hidden_events=counts.hidden,
            baseline_completed=full_success and not baseline_before,
        )

    @staticmethod
    async def _outdated_alerts(session: AsyncSession, source: SyncSource) -> Collection[str]:
        """Open alerts that a full cycle would have raised again if they were still true."""
        kinds = ["source_common_mismatch", "source_theme_collision"]
        if source is SyncSource.STAGE:
            # Fresh primary data supersedes failures of the fallback endpoints.
            kinds.append(ENDPOINT_FAILURE_ALERT)
        return (
            await session.scalars(
                select(AdminAlert.fingerprint).where(
                    AdminAlert.kind.in_(kinds),
                    AdminAlert.resolved_at.is_(None),
                )
            )
        ).all()

    async def _merge_events(
        self,
        session: AsyncSession,
        merged: Mapping[int, MergedEvent],
        observed: set[int],
        *,
        count_missing: bool,
        held_missing: Collection[int],
        baseline_before: bool,
        now: datetime,
    ) -> EventCounts:
        today_start = datetime.combine(
            now.astimezone(self._timezone).date(), time.min, self._timezone
        ).astimezone(UTC)
        updater = EventUpdater(
            session, baseline_before=baseline_before, today_start=today_start, now=now
        )
        return await updater.apply(
            merged, observed, count_missing=count_missing, held_missing=held_missing
        )

    def _normalized_now(self) -> datetime:
        return as_utc(self._clock(), "SyncService")
