"""Protection against an incomplete response that would hide many events at once."""

from __future__ import annotations

import hashlib
from collections.abc import Collection

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from terricon_events_bot.application.sync.alerts import AlertData, CycleAlerts
from terricon_events_bot.infrastructure.models import Event, SyncState

MASS_MISSING_ALERT = "source_mass_missing"
_MASS_MISSING_MIN_EVENTS = 5
_MASS_MISSING_MAX_PERCENT = 10


def missing_code(source_ids: Collection[int]) -> str:
    """Name a set of missing events, so that a confirmation cannot apply to another set."""
    value = ",".join(str(source_id) for source_id in sorted(source_ids))
    return hashlib.sha256(value.encode()).hexdigest()[:6]


async def hold_mass_missing(
    session: AsyncSession,
    sync_state: SyncState,
    observed: set[int],
    alerts: CycleAlerts,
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
                Event.source_id.not_in(observed | set(sync_state.confirmed_missing_ids)),
            )
            .order_by(Event.source_id)
        )
    ).all()
    if (
        len(unconfirmed) < _MASS_MISSING_MIN_EVENTS
        or len(unconfirmed) * 100 <= (available or 0) * _MASS_MISSING_MAX_PERCENT
    ):
        unconfirmed = []
    _set_suspected_missing(sync_state, unconfirmed, alerts)
    return frozenset(unconfirmed)


def release_listed_missing(sync_state: SyncState, observed: set[int], alerts: CycleAlerts) -> None:
    """A suspected event listed by the fallback is not missing any more."""
    suspected = sync_state.suspected_missing_ids
    remaining = [source_id for source_id in suspected if source_id not in observed]
    if len(remaining) < len(suspected):
        _set_suspected_missing(sync_state, remaining, alerts)


def _set_suspected_missing(
    sync_state: SyncState, source_ids: Collection[int], alerts: CycleAlerts
) -> None:
    sync_state.suspected_missing_ids = list(source_ids)
    if not source_ids:
        alerts.resolved.add(MASS_MISSING_ALERT)
        return
    alerts.raised[MASS_MISSING_ALERT] = AlertData(
        kind=MASS_MISSING_ALERT,
        details={"affected": len(source_ids), "code": missing_code(source_ids)},
    )


async def prune_confirmed_missing(
    session: AsyncSession, sync_state: SyncState, observed: set[int]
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
                    Event.source_id.not_in(observed),
                )
                .order_by(Event.source_id)
            )
        ).all()
    )
