"""State of the source endpoints and of the switch to the fallback source."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from terricon_events_bot.application.sync.alerts import AlertData, CycleAlerts
from terricon_events_bot.application.sync.cycle import Cycle
from terricon_events_bot.domain.enums import SyncEndpointStatus, SyncSource
from terricon_events_bot.infrastructure.models import (
    SyncEndpointState,
    SyncRunEndpoint,
    SyncState,
)

_FALLBACK_ALERT = "sync_source_fallback"
ENDPOINT_FAILURE_ALERT = "sync_endpoint_failure"


async def track_endpoints(
    session: AsyncSession, sync_run_id: int, cycle: Cycle, now: datetime, alerts: CycleAlerts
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
        status = SyncEndpointStatus.SUCCEEDED if outcome.succeeded else SyncEndpointStatus.FAILED
        state.last_attempt_at = now
        state.last_status = status
        state.last_error_code = outcome.error_code
        fingerprint = f"sync_endpoint:{outcome.key}"
        if outcome.succeeded:
            state.consecutive_failures = 0
            state.last_success_at = now
            alerts.resolved.add(fingerprint)
        else:
            state.consecutive_failures += 1
            # A failing primary endpoint is covered by the fallback; only its
            # prolonged use is reported (see track_fallback).
            if outcome.source is SyncSource.LEGACY:
                alerts.raised[fingerprint] = AlertData(
                    kind=ENDPOINT_FAILURE_ALERT,
                    details={
                        "error_code": outcome.error_code,
                        "locale": outcome.locale.value,
                        "source_theme": outcome.theme.value if outcome.theme is not None else None,
                    },
                )
        session.add(
            SyncRunEndpoint(
                sync_run_id=sync_run_id,
                source=outcome.source,
                locale=outcome.locale,
                source_theme=outcome.theme,
                status=status,
                attempts=outcome.attempts,
                records_seen=outcome.records_seen,
                error_code=outcome.error_code,
                error_details={},
                started_at=now,
                finished_at=now,
            )
        )


def track_fallback(
    sync_state: SyncState,
    cycle: Cycle,
    now: datetime,
    alert_after: timedelta,
    alerts: CycleAlerts,
) -> None:
    if cycle.source is SyncSource.STAGE:
        sync_state.fallback_since = None
        alerts.resolved.add(_FALLBACK_ALERT)
        return
    if sync_state.fallback_since is None:
        sync_state.fallback_since = now
    if now - sync_state.fallback_since >= alert_after:
        alerts.raised[_FALLBACK_ALERT] = AlertData(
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
