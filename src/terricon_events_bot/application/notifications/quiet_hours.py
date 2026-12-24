from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from zoneinfo import ZoneInfo


@dataclass(frozen=True, slots=True)
class QuietHours:
    timezone: ZoneInfo
    start: time
    end: time

    def delivery_time(self, now: datetime) -> datetime:
        if now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("Clock must return a timezone-aware datetime")
        local = now.astimezone(self.timezone)
        local_time = local.timetz().replace(tzinfo=None)
        if self.start == self.end:
            return now.astimezone(UTC)
        if self.start < self.end:
            quiet = self.start <= local_time < self.end
            release_date = local.date()
        else:
            quiet = local_time >= self.start or local_time < self.end
            release_date = local.date() + (
                timedelta(days=1) if local_time >= self.start else timedelta()
            )
        if not quiet:
            return now.astimezone(UTC)
        release = datetime.combine(release_date, self.end, tzinfo=self.timezone)
        return release.astimezone(UTC)


def local_day_start(now: datetime, timezone: ZoneInfo) -> datetime:
    return datetime.combine(now.astimezone(timezone).date(), time.min, timezone)
