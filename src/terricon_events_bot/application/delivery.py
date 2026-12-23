from __future__ import annotations

import hashlib
import logging
from collections import defaultdict
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, time, timedelta
from typing import Any, Protocol
from uuid import uuid4
from zoneinfo import ZoneInfo

from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import aliased
from sqlalchemy.sql.elements import ColumnElement

from terricon_events_bot.domain.enums import (
    BroadcastStatus,
    CategorySlug,
    ClassificationStatus,
    DeliveryStatus,
    Locale,
    NotificationType,
)
from terricon_events_bot.domain.event_changes import merge_diffs
from terricon_events_bot.domain.event_kinds import (
    KIND_ICONS,
    PROGRAM_KINDS,
    event_kind,
    is_program,
    source_types,
)
from terricon_events_bot.infrastructure.models import (
    Broadcast,
    BroadcastDelivery,
    DomainChange,
    Event,
    EventClassification,
    EventLocalization,
    NotificationDelivery,
    NotificationOutbox,
    SubscriptionCategory,
    SubscriptionSettings,
    User,
)
from terricon_events_bot.infrastructure.terricon.normalization import (
    normalize_http_url,
    registration_link,
)
from terricon_events_bot.localization import LocalizationCatalog

_LOGGER = logging.getLogger(__name__)
_TELEGRAM_TEXT_LIMIT = 4096
_SAFE_TEXT_LIMIT = 4000
_TITLE_LIMIT = 500
# Telegram shows roughly this many characters of an inline button label.
_BUTTON_TITLE_LIMIT = 40
_DEFAULT_LEASE = timedelta(minutes=5)
# How long a change of a known event waits for its reclassification.
_CLASSIFICATION_WAIT = timedelta(minutes=30)
# An unexpected error may come after Telegram has accepted the message, so a delivery gets
# one more attempt after it, not an endless series of copies.
UNEXPECTED_ERROR = "unexpected_error"
UNEXPECTED_ERROR_DELAY = timedelta(minutes=5)
_INSERT_BATCH_SIZE = 1000
# Payload of a batch whose digest has not been assembled yet. An assembled payload has no
# such key, like the ready batches queued before digests were assembled at sending.
_UNASSEMBLED = {"version": 1, "assembled": False}
# Deliveries in these states need nothing more from their batch.
_CLOSED_DELIVERY = (DeliveryStatus.SENT, DeliveryStatus.SKIPPED)


class Clock(Protocol):
    def now(self) -> datetime: ...


class SystemClock:
    def now(self) -> datetime:
        return datetime.now(UTC)


class TelegramGateway(Protocol):
    async def send_message(
        self, telegram_id: int, text: str, buttons: Sequence[EventButton] = ()
    ) -> int: ...


class TelegramSendError(Exception):
    def __init__(
        self,
        code: str,
        *,
        transient: bool = False,
        blocked: bool = False,
        retry_after: timedelta | None = None,
    ) -> None:
        super().__init__(code)
        self.code = code[:128]
        self.transient = transient
        self.blocked = blocked
        self.retry_after = retry_after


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


@dataclass(frozen=True, slots=True)
class DigestEntry:
    event_id: int
    delivery_ids: tuple[int, ...]
    notification_type: NotificationType
    title: str
    starts_at: datetime
    changed_fields: tuple[str, ...]
    url: str | None = None
    event_type: str | None = None
    # Merged {field: {"old": ..., "new": ...}} behind changed_fields; not displayed yet.
    changes: Mapping[str, Mapping[str, object]] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class EventButton:
    """Inline button under a digest message that opens the event card in the bot."""

    event_id: int
    label: str


@dataclass(frozen=True, slots=True)
class DigestChunk:
    text: str
    delivery_ids: tuple[int, ...]
    buttons: tuple[EventButton, ...] = ()


@dataclass(frozen=True, slots=True)
class MaterializeResult:
    changes: int
    deliveries: int
    outboxes: int


@dataclass(frozen=True, slots=True)
class DeliveryBatchResult:
    claimed: int
    sent: int
    retrying: int
    failed: int
    blocked: int
    skipped: int


class DigestRenderer:
    def __init__(
        self,
        localizations: LocalizationCatalog,
        *,
        timezone: ZoneInfo,
        text_limit: int = _SAFE_TEXT_LIMIT,
    ) -> None:
        if text_limit <= 0 or text_limit > _TELEGRAM_TEXT_LIMIT:
            raise ValueError("Telegram text limit is invalid")
        self._localizations = localizations
        self._timezone = timezone
        self._text_limit = text_limit

    def render(self, entries: Sequence[DigestEntry], locale: Locale) -> tuple[DigestChunk, ...]:
        sections = (
            (
                f"🆕 {self._text(locale, 'notifications.new_events')}",
                [item for item in entries if item.notification_type is NotificationType.NEW_EVENT],
            ),
            (
                f"✏️ {self._text(locale, 'notifications.important_changes')}",
                [
                    item
                    for item in entries
                    if item.notification_type is not NotificationType.NEW_EVENT
                ],
            ),
        )
        chunks: list[DigestChunk] = []
        for header, items in sections:
            if not items:
                continue
            current_lines = [header]
            current_ids: list[int] = []
            current_items: list[DigestEntry] = []
            for item in items:
                entry = self._entry_text(item, locale)
                candidate = "\n\n".join((*current_lines, entry))
                if _telegram_length(candidate) > self._text_limit and len(current_lines) > 1:
                    chunks.append(self._chunk(current_lines, current_ids, current_items, locale))
                    current_lines = [header]
                    current_ids = []
                    current_items = []
                    candidate = "\n\n".join((header, entry))
                if _telegram_length(candidate) > self._text_limit:
                    allowed = max(self._text_limit - _telegram_length(header) - 2, 1)
                    entry = _truncate_telegram(entry, allowed)
                current_lines.append(entry)
                current_ids.extend(item.delivery_ids)
                current_items.append(item)
            chunks.append(self._chunk(current_lines, current_ids, current_items, locale))
        return tuple(chunks)

    def _chunk(
        self,
        lines: Sequence[str],
        delivery_ids: Sequence[int],
        items: Sequence[DigestEntry],
        locale: Locale,
    ) -> DigestChunk:
        return DigestChunk("\n\n".join(lines), tuple(delivery_ids), self._buttons(items, locale))

    def _buttons(self, items: Sequence[DigestEntry], locale: Locale) -> tuple[EventButton, ...]:
        # A cancelled event has no card left to open.
        openable = [
            item for item in items if item.notification_type is not NotificationType.CANCELLATION
        ]
        if len(openable) == 1:
            label = f"📋 {self._text(locale, 'notifications.open_event')}"
            return (EventButton(openable[0].event_id, label),)
        buttons = []
        for item in openable:
            title = " ".join(item.title.split())
            if len(title) > _BUTTON_TITLE_LIMIT:
                title = title[: _BUTTON_TITLE_LIMIT - 1].rstrip() + "…"
            buttons.append(EventButton(item.event_id, f"📋 {title}"))
        return tuple(buttons)

    def _entry_text(self, entry: DigestEntry, locale: Locale) -> str:
        title = " ".join(entry.title.split())[:_TITLE_LIMIT]
        kind = event_kind(entry.event_type)
        if kind is not None:
            title = f"{KIND_ICONS[kind]} {self._text(locale, f'kinds.{kind.value}')}: {title}"
        date = entry.starts_at.astimezone(self._timezone).strftime("%d.%m.%Y %H:%M")
        lines = [f"• {title}", f"📅 {date}"]
        if entry.notification_type is NotificationType.CANCELLATION:
            lines.append(f"❌ {self._text(locale, 'notifications.cancelled')}")
            return "\n".join(lines)
        if entry.url is not None:
            lines.append(f"🔗 {entry.url}")
        if entry.changed_fields:
            labels = [
                self._text(locale, f"notifications.fields.{field}")
                for field in entry.changed_fields
                if field
                in {
                    "address",
                    "format",
                    "is_available",
                    "registration_url",
                    "starts_at",
                    "state",
                    "titles",
                }
            ]
            if labels:
                lines.append(f"{self._text(locale, 'notifications.changed')}: {', '.join(labels)}")
        return "\n".join(lines)

    def _text(self, locale: Locale, key: str) -> str:
        return self._localizations.get(locale, key)


def _telegram_length(value: str) -> int:
    """Telegram limits message text in UTF-16 code units, where most emoji take two."""
    return len(value.encode("utf-16-le")) // 2


def _truncate_telegram(value: str, limit: int) -> str:
    # A surrogate pair cut in half is dropped rather than sent broken.
    return value.encode("utf-16-le")[: limit * 2].decode("utf-16-le", errors="ignore")


def _local_day_start(now: datetime, timezone: ZoneInfo) -> datetime:
    return datetime.combine(now.astimezone(timezone).date(), time.min, timezone)


def _is_unassembled(payload: Mapping[str, Any]) -> bool:
    return payload.get("assembled") is False


def digest_entry_type(
    notification_types: Collection[NotificationType],
    changes: Mapping[str, Mapping[str, object]],
    *,
    is_available: bool,
    starts_at: datetime,
    now: datetime,
    day_start: datetime,
) -> NotificationType | None:
    """Choose what a digest says about an event now; None when its deliveries are outdated.

    ``changes`` are the merged changes of the batch, see ``merge_diffs``.
    """
    if NotificationType.NEW_EVENT in notification_types:
        return NotificationType.NEW_EVENT if is_available and starts_at >= day_start else None
    if starts_at <= now or not changes:
        return None
    became_unavailable = changes.get("is_available", {}).get("new") is False
    if is_available:
        return None if became_unavailable else NotificationType.IMPORTANT_CHANGE
    if became_unavailable and NotificationType.CANCELLATION in notification_types:
        return NotificationType.CANCELLATION
    return None


def _delivery_is_held() -> ColumnElement[bool]:
    """The delivery has to wait for something else about its event.

    Either the event has a change nobody has been assigned yet: a digest assembled now would
    contradict the event or lose what that change completes. Or an earlier message about the
    event is still on its way to the user in a claimed batch and must not be overtaken.
    Among unassembled batches only the later one waits, so they never wait for each other.
    """
    waiting_change = select(DomainChange.id).where(
        DomainChange.event_id == NotificationDelivery.event_id,
        DomainChange.materialized_at.is_(None),
    )
    earlier = aliased(NotificationDelivery)
    batch = aliased(NotificationOutbox)
    unfinished_message = (
        select(earlier.id)
        .join(batch, batch.id == earlier.outbox_id)
        .where(
            earlier.user_id == NotificationDelivery.user_id,
            earlier.event_id == NotificationDelivery.event_id,
            # The part with this event may have been sent already.
            earlier.status.not_in(_CLOSED_DELIVERY),
            batch.status.in_((DeliveryStatus.PROCESSING, DeliveryStatus.RETRY_WAIT)),
            or_(
                ~batch.payload.contains(_UNASSEMBLED),
                NotificationDelivery.outbox_id.is_(None),
                batch.id < NotificationDelivery.outbox_id,
            ),
        )
    )
    return or_(
        waiting_change.correlate(NotificationDelivery).exists(),
        unfinished_message.correlate(NotificationDelivery).exists(),
    )


def _event_is_unannounced() -> ColumnElement[bool]:
    """The announcement never reached the user and nothing else about the event was sent."""
    other = aliased(NotificationDelivery)
    same_event = and_(
        other.user_id == NotificationDelivery.user_id,
        other.event_id == NotificationDelivery.event_id,
    )
    lost_announcement = select(other.id).where(
        same_event,
        other.notification_type == NotificationType.NEW_EVENT,
        other.status.in_((DeliveryStatus.SKIPPED, DeliveryStatus.FAILED, DeliveryStatus.BLOCKED)),
    )
    sent = select(other.id).where(same_event, other.status == DeliveryStatus.SENT)
    return and_(
        lost_announcement.correlate(NotificationDelivery).exists(),
        ~sent.correlate(NotificationDelivery).exists(),
    )


class OutboxService:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        quiet_hours: QuietHours,
        *,
        clock: Clock | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._quiet_hours = quiet_hours
        self._clock = clock or SystemClock()

    async def materialize(self, *, limit: int = 200) -> MaterializeResult:
        if limit <= 0:
            raise ValueError("Materialization limit must be positive")
        now = self._now()
        # Filtered in SQL so that waiting changes do not take the batch limit.
        classification_pending = (
            select(EventClassification.event_id)
            .where(
                EventClassification.event_id == DomainChange.event_id,
                EventClassification.status.in_(
                    (ClassificationStatus.PENDING, ClassificationStatus.RETRY_WAIT)
                ),
            )
            .exists()
        )
        # Program recipients do not depend on categories, so there is nothing to wait for.
        program_event = (
            select(Event.id)
            .where(
                Event.id == DomainChange.event_id,
                Event.event_type.in_(source_types(*PROGRAM_KINDS)),
            )
            .exists()
        )
        wait_expired = and_(
            DomainChange.notification_type != NotificationType.NEW_EVENT,
            DomainChange.created_at <= now - _CLASSIFICATION_WAIT,
        )
        async with self._session_factory() as session:
            async with session.begin():
                changes = list(
                    (
                        await session.scalars(
                            select(DomainChange)
                            .where(
                                DomainChange.materialized_at.is_(None),
                                or_(~classification_pending, program_event, wait_expired),
                            )
                            .order_by(DomainChange.id)
                            .limit(limit)
                            .with_for_update(skip_locked=True)
                        )
                    ).all()
                )
                ended_event_ids, started_event_ids = await self._past_event_ids(
                    session, {change.event_id for change in changes}, now
                )
                inserted = 0
                for change in changes:
                    # Source updates once the event has started (recording links, archive
                    # cleanup) are not actionable for subscribers. A new event stays
                    # current until the end of its local day, like in the catalog.
                    silenced = change.event_id in (
                        started_event_ids
                        if change.notification_type is not NotificationType.NEW_EVENT
                        else ended_event_ids
                    )
                    recipient_ids = () if silenced else await self._recipient_ids(session, change)
                    if recipient_ids:
                        for offset in range(0, len(recipient_ids), _INSERT_BATCH_SIZE):
                            batch = recipient_ids[offset : offset + _INSERT_BATCH_SIZE]
                            statement = pg_insert(NotificationDelivery).values(
                                [
                                    {
                                        "user_id": user_id,
                                        "domain_change_id": change.id,
                                        "event_id": change.event_id,
                                        "event_revision": change.event_revision,
                                        "notification_type": change.notification_type,
                                        "status": DeliveryStatus.PENDING,
                                    }
                                    for user_id in batch
                                ]
                            )
                            result = await session.execute(
                                statement.on_conflict_do_nothing(
                                    constraint="uq_notification_deliveries_idempotency"
                                ).returning(NotificationDelivery.id)
                            )
                            inserted += len(result.scalars().all())
                    change.materialized_at = now
                await session.flush()
                # Not only the recipients of these changes: a delivery held earlier is free
                # once nothing about its event is waiting, whoever that was for.
                user_ids = tuple(
                    (
                        await session.scalars(
                            select(NotificationDelivery.user_id)
                            .where(
                                NotificationDelivery.status == DeliveryStatus.PENDING,
                                NotificationDelivery.outbox_id.is_(None),
                                ~_delivery_is_held(),
                            )
                            .distinct()
                            .order_by(NotificationDelivery.user_id)
                        )
                    ).all()
                )
                outboxes = 0
                for user_id in user_ids:
                    if await self._bundle_user(session, user_id, now):
                        outboxes += 1
                return MaterializeResult(len(changes), inserted, outboxes)

    async def _past_event_ids(
        self, session: AsyncSession, event_ids: set[int], now: datetime
    ) -> tuple[set[int], set[int]]:
        """Return events whose local day has ended and events that have started."""
        today_start = _local_day_start(now, self._quiet_hours.timezone)
        rows = (
            await session.execute(
                select(Event.id, Event.starts_at).where(
                    Event.id.in_(event_ids), Event.starts_at <= now
                )
            )
        ).tuples()
        started: set[int] = set()
        ended: set[int] = set()
        for event_id, starts_at in rows:
            started.add(event_id)
            if starts_at < today_start:
                ended.add(event_id)
        return ended, started

    async def _recipient_ids(self, session: AsyncSession, change: DomainChange) -> tuple[int, ...]:
        event_type = await session.scalar(
            select(Event.event_type).where(Event.id == change.event_id)
        )
        if is_program(event_type):
            # Programs have their own opt-in, independent of event categories.
            return tuple(
                (
                    await session.scalars(
                        select(User.id)
                        .where(
                            User.is_active.is_(True),
                            User.access_granted.is_(True),
                            User.program_notifications.is_(True),
                        )
                        .order_by(User.id)
                    )
                ).all()
            )
        category_values = set(change.old_categories) | set(change.new_categories)
        categories = [
            category
            for value in category_values
            if (category := CategorySlug._value2member_map_.get(value)) is not None
        ]
        subscription_condition: ColumnElement[bool] = SubscriptionSettings.subscribe_all.is_(True)
        if categories:
            subscription_condition = or_(
                subscription_condition,
                select(SubscriptionCategory.user_id)
                .where(
                    SubscriptionCategory.user_id == User.id,
                    SubscriptionCategory.category.in_(categories),
                )
                .exists(),
            )
        return tuple(
            (
                await session.scalars(
                    select(User.id)
                    .join(SubscriptionSettings, SubscriptionSettings.user_id == User.id)
                    .where(
                        User.is_active.is_(True),
                        User.access_granted.is_(True),
                        subscription_condition,
                    )
                    .order_by(User.id)
                )
            ).all()
        )

    async def _bundle_user(self, session: AsyncSession, user_id: int, now: datetime) -> bool:
        user = await session.scalar(select(User).where(User.id == user_id).with_for_update())
        if user is None:
            return False
        pending_ids = tuple(
            (
                await session.scalars(
                    select(NotificationDelivery.id)
                    .where(
                        NotificationDelivery.user_id == user_id,
                        NotificationDelivery.status == DeliveryStatus.PENDING,
                        NotificationDelivery.outbox_id.is_(None),
                        ~_delivery_is_held(),
                    )
                    .order_by(NotificationDelivery.id)
                )
            ).all()
        )
        if not pending_ids:
            return False
        if not user.is_active or not user.access_granted:
            await session.execute(
                update(NotificationDelivery)
                .where(NotificationDelivery.id.in_(pending_ids))
                .values(status=DeliveryStatus.BLOCKED, last_error_code="inactive_user")
            )
            return False
        available_at = self._quiet_hours.delivery_time(now)
        active = (
            await session.scalars(
                select(NotificationOutbox)
                .where(
                    NotificationOutbox.user_id == user_id,
                    NotificationOutbox.status.in_(
                        (
                            DeliveryStatus.PENDING,
                            DeliveryStatus.PROCESSING,
                            DeliveryStatus.RETRY_WAIT,
                        )
                    ),
                )
                .order_by(NotificationOutbox.id)
                .with_for_update()
            )
        ).all()
        # Changes of one event are summed up only within a batch, so a waiting batch takes
        # everything new, also a night one in the morning. Only a batch that is still to be
        # assembled can: the parts of an assembled one never change.
        outbox = next(
            (
                item
                for item in active
                if item.status is DeliveryStatus.PENDING
                and item.available_at <= available_at
                and _is_unassembled(item.payload)
            ),
            None,
        )
        created = outbox is None
        if outbox is None:
            batch_id = uuid4()
            if available_at > now:
                batch_key = f"quiet:{user_id}:{available_at.isoformat()}"
            else:
                digest = hashlib.sha256(
                    ",".join(str(item) for item in pending_ids).encode()
                ).hexdigest()
                batch_key = f"digest:{user_id}:{digest}"
            # A delivery detached from a batch still in sending may lead to the same key.
            if any(item.batch_key == batch_key for item in active):
                batch_key = f"{batch_key}:{batch_id}"
            outbox = NotificationOutbox(
                user_id=user_id,
                batch_id=batch_id,
                batch_key=batch_key,
                status=DeliveryStatus.PENDING,
                payload=dict(_UNASSEMBLED),
                available_at=available_at,
            )
            session.add(outbox)
            await session.flush()
        await session.execute(
            update(NotificationDelivery)
            .where(NotificationDelivery.id.in_(pending_ids))
            .values(outbox_id=outbox.id)
        )
        return created

    def _now(self) -> datetime:
        now = self._clock.now()
        if now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("Outbox clock must return a timezone-aware datetime")
        return now.astimezone(UTC)


class DeliveryWorker:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        gateway: TelegramGateway,
        renderer: DigestRenderer,
        quiet_hours: QuietHours,
        *,
        clock: Clock | None = None,
        lease: timedelta = _DEFAULT_LEASE,
    ) -> None:
        if lease <= timedelta():
            raise ValueError("Delivery lease must be positive")
        self._session_factory = session_factory
        self._gateway = gateway
        self._renderer = renderer
        self._quiet_hours = quiet_hours
        self._clock = clock or SystemClock()
        self._lease = lease

    async def run_batch(self, *, limit: int = 50) -> DeliveryBatchResult:
        if limit <= 0:
            raise ValueError("Delivery batch limit must be positive")
        outbox_ids = await self._claim(limit)
        counts: defaultdict[str, int] = defaultdict(int)
        errors: list[Exception] = []
        for outbox_id in outbox_ids:
            # The other claimed batches must not wait for their lease because of this one.
            try:
                outcome = await self._deliver(outbox_id)
            except Exception as error:
                errors.append(error)
                try:
                    await self._record_unexpected_error(outbox_id)
                except Exception as record_error:
                    # The batch is claimed again when its lease ends.
                    _LOGGER.error(
                        "Digest failure could not be stored",
                        extra={"error_code": type(record_error).__name__},
                    )
            else:
                counts[outcome] += 1
        if errors:
            for other in errors[1:]:
                _LOGGER.error(
                    "Another digest failed in the same run",
                    extra={"error_code": type(other).__name__},
                )
            raise errors[0]
        return DeliveryBatchResult(
            claimed=len(outbox_ids),
            sent=counts["sent"],
            retrying=counts["retrying"],
            failed=counts["failed"],
            blocked=counts["blocked"],
            skipped=counts["skipped"],
        )

    async def _claim(self, limit: int) -> tuple[int, ...]:
        now = self._now()
        # Retries and stale leases wait for the end of quiet hours too.
        if self._quiet_hours.delivery_time(now) > now:
            return ()
        stale_before = now - self._lease
        async with self._session_factory() as session:
            async with session.begin():
                rows = list(
                    (
                        await session.scalars(
                            select(NotificationOutbox)
                            .where(
                                or_(
                                    and_(
                                        NotificationOutbox.status.in_(
                                            (
                                                DeliveryStatus.PENDING,
                                                DeliveryStatus.RETRY_WAIT,
                                            )
                                        ),
                                        NotificationOutbox.available_at <= now,
                                    ),
                                    and_(
                                        NotificationOutbox.status == DeliveryStatus.PROCESSING,
                                        or_(
                                            NotificationOutbox.locked_at.is_(None),
                                            NotificationOutbox.locked_at <= stale_before,
                                        ),
                                    ),
                                )
                            )
                            .order_by(NotificationOutbox.available_at, NotificationOutbox.id)
                            .limit(limit)
                            .with_for_update(skip_locked=True)
                        )
                    ).all()
                )
                for outbox in rows:
                    outbox.status = DeliveryStatus.PROCESSING
                    outbox.locked_at = now
                    outbox.attempts += 1
                    await session.execute(
                        update(NotificationDelivery)
                        .where(
                            NotificationDelivery.outbox_id == outbox.id,
                            NotificationDelivery.status.not_in(_CLOSED_DELIVERY),
                        )
                        .values(
                            status=DeliveryStatus.PROCESSING,
                            attempts=NotificationDelivery.attempts + 1,
                        )
                    )
                return tuple(row.id for row in rows)

    async def _deliver(self, outbox_id: int) -> str:
        if await self._assemble(outbox_id):
            return "skipped"
        async with self._session_factory() as session:
            outbox = await session.get(NotificationOutbox, outbox_id)
            if outbox is None or outbox.status is not DeliveryStatus.PROCESSING:
                return "failed"
            user = await session.get(User, outbox.user_id)
            if user is None or not user.is_active or not user.access_granted:
                await self._block_user(outbox.user_id, "inactive_user")
                return "blocked"
            telegram_id = user.telegram_id
            sent_count = len(outbox.telegram_message_ids)
            try:
                chunks = self._payload_chunks(outbox.payload)
            except ValueError:
                await self._fail(outbox_id, "invalid_payload")
                return "failed"
        for chunk in chunks[sent_count:]:
            try:
                message_id = await self._gateway.send_message(
                    telegram_id, chunk.text, chunk.buttons
                )
            except TelegramSendError as error:
                if error.blocked:
                    await self._block_user(outbox.user_id, error.code)
                    return "blocked"
                if error.transient:
                    return "retrying" if await self._retry(outbox_id, error) else "failed"
                await self._fail(outbox_id, error.code)
                return "failed"
            await self._ack_chunk(outbox_id, message_id, chunk.delivery_ids)
        return "sent" if await self._complete(outbox_id) else "failed"

    async def _assemble(self, outbox_id: int) -> bool:
        """Freeze the parts of a claimed batch before its first message.

        Commits on its own, so an interrupted sending resumes with the same parts and
        language. Returns True when nothing is worth sending and the batch was closed.
        """
        now = self._now()
        async with self._session_factory() as session:
            async with session.begin():
                outbox = await session.get(NotificationOutbox, outbox_id, with_for_update=True)
                if (
                    outbox is None
                    or outbox.status is not DeliveryStatus.PROCESSING
                    or not _is_unassembled(outbox.payload)
                ):
                    return False
                locale = (
                    await session.scalars(select(User.locale).where(User.id == outbox.user_id))
                ).one()
                rows = await self._batch_rows(session, outbox_id)
                held_ids = [row.id for row in rows if row.is_held]
                if held_ids:
                    await session.execute(
                        update(NotificationDelivery)
                        .where(NotificationDelivery.id.in_(held_ids))
                        .values(status=DeliveryStatus.PENDING, outbox_id=None)
                    )
                entries = self._digest_entries(
                    [row for row in rows if not row.is_held], locale, now
                )
                shown_ids = [item for entry in entries for item in entry.delivery_ids]
                await session.execute(
                    update(NotificationDelivery)
                    .where(
                        NotificationDelivery.outbox_id == outbox_id,
                        NotificationDelivery.id.not_in(shown_ids),
                    )
                    .values(status=DeliveryStatus.SKIPPED)
                )
                if not entries:
                    outbox.status = DeliveryStatus.SKIPPED
                    outbox.locked_at = None
                    return True
                outbox.payload = {
                    "version": 1,
                    "locale": locale.value,
                    "chunks": [
                        {
                            "text": chunk.text,
                            "delivery_ids": list(chunk.delivery_ids),
                            "buttons": [
                                [button.event_id, button.label] for button in chunk.buttons
                            ],
                        }
                        for chunk in self._renderer.render(entries, locale)
                    ],
                }
                return False

    @staticmethod
    async def _batch_rows(session: AsyncSession, outbox_id: int) -> Sequence[Any]:
        # One statement: the event, its texts and its waiting changes must come from one
        # snapshot, or a sync committing in between would mix two revisions of the event.
        ru, kz = aliased(EventLocalization), aliased(EventLocalization)
        return (
            await session.execute(
                select(
                    NotificationDelivery.id,
                    NotificationDelivery.event_id,
                    NotificationDelivery.notification_type,
                    DomainChange.change_data,
                    Event.starts_at,
                    Event.is_available,
                    Event.registration_url,
                    Event.recording_url,
                    Event.event_type,
                    ru.title.label("title_ru"),
                    kz.title.label("title_kz"),
                    ru.details_url.label("details_url_ru"),
                    kz.details_url.label("details_url_kz"),
                    _delivery_is_held().label("is_held"),
                    _event_is_unannounced().label("is_unannounced"),
                )
                .join(DomainChange, DomainChange.id == NotificationDelivery.domain_change_id)
                .join(Event, Event.id == NotificationDelivery.event_id)
                .outerjoin(ru, and_(ru.event_id == Event.id, ru.locale == Locale.RU))
                .outerjoin(kz, and_(kz.event_id == Event.id, kz.locale == Locale.KZ))
                .where(NotificationDelivery.outbox_id == outbox_id)
                .order_by(
                    NotificationDelivery.event_id,
                    NotificationDelivery.event_revision,
                    NotificationDelivery.id,
                )
            )
        ).all()

    def _digest_entries(
        self, rows: Sequence[Any], locale: Locale, now: datetime
    ) -> tuple[DigestEntry, ...]:
        """Describe the events of the batch as they are now, without the outdated ones."""
        grouped: dict[int, list[Any]] = defaultdict(list)
        for row in rows:
            grouped[row.event_id].append(row)
        entries: list[DigestEntry] = []
        day_start = _local_day_start(now, self._quiet_hours.timezone)
        for event_id, event_rows in grouped.items():
            event = event_rows[0]
            types = {row.notification_type for row in event_rows}
            if event.is_unannounced:
                types.add(NotificationType.NEW_EVENT)
            # A new event is announced with its current data, whatever changed since.
            changes = (
                {}
                if NotificationType.NEW_EVENT in types
                else merge_diffs(row.change_data for row in event_rows)
            )
            entry_type = digest_entry_type(
                types,
                changes,
                is_available=event.is_available,
                starts_at=event.starts_at,
                now=now,
                day_start=day_start,
            )
            if entry_type is None:
                continue
            titles = {Locale.RU: event.title_ru, Locale.KZ: event.title_kz}
            title = titles[locale] or event.title_ru or event.title_kz
            details = {Locale.RU: event.details_url_ru, Locale.KZ: event.details_url_kz}
            details_url = details[locale] or event.details_url_ru or event.details_url_kz
            entries.append(
                DigestEntry(
                    event_id=event_id,
                    delivery_ids=tuple(row.id for row in event_rows),
                    notification_type=entry_type,
                    title=title or f"Event {event_id}",
                    starts_at=event.starts_at,
                    changed_fields=tuple(changes),
                    url=(
                        registration_link(event.registration_url, details_url)
                        or normalize_http_url(event.recording_url or "")
                    ),
                    event_type=event.event_type,
                    changes=changes,
                )
            )
        return tuple(
            sorted(
                entries,
                key=lambda item: (
                    item.notification_type is not NotificationType.NEW_EVENT,
                    item.starts_at,
                    item.event_id,
                ),
            )
        )

    @staticmethod
    def _payload_chunks(payload: Mapping[str, Any]) -> tuple[DigestChunk, ...]:
        if payload.get("version") != 1 or not isinstance(payload.get("chunks"), list):
            raise ValueError("Unsupported outbox payload")
        chunks: list[DigestChunk] = []
        for raw in payload["chunks"]:
            if not isinstance(raw, dict):
                raise ValueError("Invalid outbox chunk")
            text = raw.get("text")
            delivery_ids = raw.get("delivery_ids")
            if (
                not isinstance(text, str)
                or not text
                or len(text) > _TELEGRAM_TEXT_LIMIT
                or not isinstance(delivery_ids, list)
                or not delivery_ids
                or any(not isinstance(item, int) or isinstance(item, bool) for item in delivery_ids)
            ):
                raise ValueError("Invalid outbox chunk")
            # Payloads queued before buttons existed have no "buttons" key.
            buttons = raw.get("buttons", [])
            if not isinstance(buttons, list) or any(
                not isinstance(button, list)
                or len(button) != 2
                or not isinstance(button[0], int)
                or isinstance(button[0], bool)
                or not isinstance(button[1], str)
                or not button[1]
                for button in buttons
            ):
                raise ValueError("Invalid outbox chunk")
            chunks.append(
                DigestChunk(
                    text=text,
                    delivery_ids=tuple(delivery_ids),
                    buttons=tuple(EventButton(event_id, label) for event_id, label in buttons),
                )
            )
        if not chunks:
            raise ValueError("Empty outbox payload")
        return tuple(chunks)

    async def _ack_chunk(
        self, outbox_id: int, message_id: int, delivery_ids: tuple[int, ...]
    ) -> None:
        now = self._now()
        async with self._session_factory() as session:
            async with session.begin():
                outbox = await session.get(NotificationOutbox, outbox_id, with_for_update=True)
                if outbox is None or outbox.status is not DeliveryStatus.PROCESSING:
                    raise RuntimeError("Claimed outbox is no longer processing")
                outbox.telegram_message_ids = [*outbox.telegram_message_ids, message_id]
                outbox.locked_at = now
                await session.execute(
                    update(NotificationDelivery)
                    .where(
                        NotificationDelivery.outbox_id == outbox_id,
                        NotificationDelivery.id.in_(delivery_ids),
                        NotificationDelivery.status == DeliveryStatus.PROCESSING,
                    )
                    .values(status=DeliveryStatus.SENT, sent_at=now, next_attempt_at=None)
                )

    async def _complete(self, outbox_id: int) -> bool:
        now = self._now()
        async with self._session_factory() as session:
            async with session.begin():
                outbox = await session.get(NotificationOutbox, outbox_id, with_for_update=True)
                if outbox is None:
                    return False
                remaining = await session.scalar(
                    select(NotificationDelivery.id).where(
                        NotificationDelivery.outbox_id == outbox_id,
                        NotificationDelivery.status.not_in(_CLOSED_DELIVERY),
                    )
                )
                if remaining is not None:
                    outbox.status = DeliveryStatus.FAILED
                    outbox.locked_at = None
                    outbox.last_error_code = "incomplete_payload"
                    await session.execute(
                        update(NotificationDelivery)
                        .where(
                            NotificationDelivery.outbox_id == outbox_id,
                            NotificationDelivery.status.not_in(_CLOSED_DELIVERY),
                        )
                        .values(
                            status=DeliveryStatus.FAILED,
                            last_error_code="incomplete_payload",
                        )
                    )
                    return False
                outbox.status = DeliveryStatus.SENT
                outbox.sent_at = now
                outbox.locked_at = None
                outbox.last_error_code = None
                return True

    async def _retry(self, outbox_id: int, error: TelegramSendError) -> bool:
        now = self._now()
        async with self._session_factory() as session:
            async with session.begin():
                outbox = await session.get(NotificationOutbox, outbox_id, with_for_update=True)
                # The batch may have been blocked while Telegram was answering.
                if outbox is None or outbox.status is not DeliveryStatus.PROCESSING:
                    return False
                backoff = timedelta(seconds=min(30 * (2 ** min(outbox.attempts - 1, 7)), 3600))
                delay = max(backoff, error.retry_after or timedelta())
                next_attempt = now + delay
                outbox.status = DeliveryStatus.RETRY_WAIT
                outbox.available_at = next_attempt
                outbox.locked_at = None
                outbox.last_error_code = error.code
                await session.execute(
                    update(NotificationDelivery)
                    .where(
                        NotificationDelivery.outbox_id == outbox_id,
                        NotificationDelivery.status == DeliveryStatus.PROCESSING,
                    )
                    .values(
                        status=DeliveryStatus.RETRY_WAIT,
                        next_attempt_at=next_attempt,
                        last_error_code=error.code,
                    )
                )
                return True

    async def _record_unexpected_error(self, outbox_id: int) -> None:
        """Allow one more attempt after an unexpected error, then give the batch up.

        A known transient error overwrites the code, so only errors in a row count.
        """
        next_attempt = self._now() + UNEXPECTED_ERROR_DELAY
        async with self._session_factory() as session:
            async with session.begin():
                outbox = await session.get(NotificationOutbox, outbox_id, with_for_update=True)
                if outbox is None or outbox.status is not DeliveryStatus.PROCESSING:
                    return
                repeated = outbox.last_error_code == UNEXPECTED_ERROR
                status = DeliveryStatus.FAILED if repeated else DeliveryStatus.RETRY_WAIT
                outbox.status = status
                if not repeated:
                    outbox.available_at = next_attempt
                outbox.locked_at = None
                outbox.last_error_code = UNEXPECTED_ERROR
                await session.execute(
                    update(NotificationDelivery)
                    .where(
                        NotificationDelivery.outbox_id == outbox_id,
                        NotificationDelivery.status.not_in(_CLOSED_DELIVERY),
                    )
                    .values(
                        status=status,
                        next_attempt_at=None if repeated else next_attempt,
                        last_error_code=UNEXPECTED_ERROR,
                    )
                )

    async def _fail(self, outbox_id: int, code: str) -> None:
        async with self._session_factory() as session:
            async with session.begin():
                outbox = await session.get(NotificationOutbox, outbox_id, with_for_update=True)
                if outbox is None or outbox.status is not DeliveryStatus.PROCESSING:
                    return
                outbox.status = DeliveryStatus.FAILED
                outbox.locked_at = None
                outbox.last_error_code = code[:128]
                await session.execute(
                    update(NotificationDelivery)
                    .where(
                        NotificationDelivery.outbox_id == outbox_id,
                        NotificationDelivery.status.not_in(_CLOSED_DELIVERY),
                    )
                    .values(status=DeliveryStatus.FAILED, last_error_code=code[:128])
                )

    async def _block_user(self, user_id: int, code: str) -> None:
        now = self._now()
        async with self._session_factory() as session:
            async with session.begin():
                broadcast_ids = set(
                    (
                        await session.scalars(
                            select(BroadcastDelivery.broadcast_id).where(
                                BroadcastDelivery.user_id == user_id,
                                BroadcastDelivery.status.in_(
                                    (
                                        DeliveryStatus.PENDING,
                                        DeliveryStatus.PROCESSING,
                                        DeliveryStatus.RETRY_WAIT,
                                    )
                                ),
                            )
                        )
                    ).all()
                )
                await session.execute(
                    update(User).where(User.id == user_id).values(is_active=False)
                )
                await session.execute(
                    update(NotificationOutbox)
                    .where(
                        NotificationOutbox.user_id == user_id,
                        NotificationOutbox.status.in_(
                            (
                                DeliveryStatus.PENDING,
                                DeliveryStatus.PROCESSING,
                                DeliveryStatus.RETRY_WAIT,
                            )
                        ),
                    )
                    .values(
                        status=DeliveryStatus.BLOCKED,
                        locked_at=None,
                        last_error_code=code[:128],
                    )
                )
                await session.execute(
                    update(NotificationDelivery)
                    .where(
                        NotificationDelivery.user_id == user_id,
                        NotificationDelivery.status.in_(
                            (
                                DeliveryStatus.PENDING,
                                DeliveryStatus.PROCESSING,
                                DeliveryStatus.RETRY_WAIT,
                            )
                        ),
                    )
                    .values(status=DeliveryStatus.BLOCKED, last_error_code=code[:128])
                )
                await session.execute(
                    update(BroadcastDelivery)
                    .where(
                        BroadcastDelivery.user_id == user_id,
                        BroadcastDelivery.status.in_(
                            (
                                DeliveryStatus.PENDING,
                                DeliveryStatus.PROCESSING,
                                DeliveryStatus.RETRY_WAIT,
                            )
                        ),
                    )
                    .values(
                        status=DeliveryStatus.BLOCKED,
                        locked_at=None,
                        last_error_code=code[:128],
                    )
                )
                for broadcast_id in sorted(broadcast_ids):
                    broadcast = await session.get(Broadcast, broadcast_id, with_for_update=True)
                    if broadcast is None:
                        continue
                    count_rows = (
                        await session.execute(
                            select(BroadcastDelivery.status, func.count())
                            .where(BroadcastDelivery.broadcast_id == broadcast_id)
                            .group_by(BroadcastDelivery.status)
                        )
                    ).all()
                    counts = {status: count for status, count in count_rows}
                    broadcast.sent_count = counts.get(DeliveryStatus.SENT, 0)
                    broadcast.failed_count = counts.get(DeliveryStatus.FAILED, 0) + counts.get(
                        DeliveryStatus.BLOCKED, 0
                    )
                    unfinished = sum(
                        counts.get(status, 0)
                        for status in (
                            DeliveryStatus.PENDING,
                            DeliveryStatus.PROCESSING,
                            DeliveryStatus.RETRY_WAIT,
                        )
                    )
                    if unfinished == 0 and broadcast.status in (
                        BroadcastStatus.READY,
                        BroadcastStatus.RUNNING,
                    ):
                        broadcast.status = BroadcastStatus.COMPLETED
                        broadcast.completed_at = now

    def _now(self) -> datetime:
        now = self._clock.now()
        if now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("Delivery clock must return a timezone-aware datetime")
        return now.astimezone(UTC)
