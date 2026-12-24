"""Admin alerts raised and resolved by one synchronization cycle."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from terricon_events_bot.infrastructure.models import AdminAlert


@dataclass(frozen=True, slots=True)
class AlertData:
    kind: str
    details: dict[str, object]


@dataclass(slots=True)
class CycleAlerts:
    """Alerts by fingerprint; one that is both raised and resolved stays raised."""

    raised: dict[str, AlertData] = field(default_factory=dict)
    resolved: set[str] = field(default_factory=set)

    async def save(self, session: AsyncSession, now: datetime) -> None:
        resolved = self.resolved - self.raised.keys()
        if resolved:
            await session.execute(
                update(AdminAlert)
                .where(
                    AdminAlert.fingerprint.in_(resolved),
                    AdminAlert.resolved_at.is_(None),
                )
                .values(resolved_at=now, last_seen_at=now)
            )
        if not self.raised:
            return
        existing = {
            alert.fingerprint: alert
            for alert in (
                await session.scalars(
                    select(AdminAlert).where(
                        AdminAlert.fingerprint.in_(self.raised),
                        AdminAlert.resolved_at.is_(None),
                    )
                )
            ).all()
        }
        for fingerprint, alert_data in self.raised.items():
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
