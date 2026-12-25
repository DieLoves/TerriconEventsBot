from __future__ import annotations

import logging
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import and_, or_, select, true, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from terricon_events_bot.application.clock import Clock, SystemClock, as_utc
from terricon_events_bot.application.notifications.assembly import DigestAssembler
from terricon_events_bot.application.notifications.conditions import CLOSED_DELIVERY
from terricon_events_bot.application.notifications.digest import DigestRenderer
from terricon_events_bot.application.notifications.gateway import (
    UNEXPECTED_ERROR,
    UNEXPECTED_ERROR_DELAY,
    TelegramGateway,
    TelegramSendError,
    retry_delay,
)
from terricon_events_bot.application.notifications.payload import payload_chunks
from terricon_events_bot.application.notifications.quiet_hours import QuietHours
from terricon_events_bot.application.notifications.reminders import (
    Reminder,
    compose_reminder,
    ignores_quiet_hours,
)
from terricon_events_bot.application.recipients import disable_recipient
from terricon_events_bot.domain.enums import DeliveryStatus
from terricon_events_bot.infrastructure.models import (
    NotificationDelivery,
    NotificationOutbox,
    User,
)

_LOGGER = logging.getLogger(__name__)
_DEFAULT_LEASE = timedelta(minutes=5)


@dataclass(frozen=True, slots=True)
class DeliveryBatchResult:
    claimed: int
    sent: int
    retrying: int
    failed: int
    blocked: int
    skipped: int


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
        self._assembler = DigestAssembler(session_factory, renderer, quiet_hours)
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
        quiet = self._quiet_hours.delivery_time(now) > now
        allowed = ignores_quiet_hours() if quiet else true()
        stale_before = now - self._lease
        async with self._session_factory() as session:
            async with session.begin():
                rows = list(
                    (
                        await session.scalars(
                            select(NotificationOutbox)
                            .where(
                                allowed,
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
                                ),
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
                            NotificationDelivery.status.not_in(CLOSED_DELIVERY),
                        )
                        .values(
                            status=DeliveryStatus.PROCESSING,
                            attempts=NotificationDelivery.attempts + 1,
                        )
                    )
                return tuple(row.id for row in rows)

    async def _deliver(self, outbox_id: int) -> str:
        if await self._assembler.assemble(outbox_id, self._now()):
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
                reminder = Reminder.from_payload(outbox.payload)
                chunks = payload_chunks(outbox.payload) if reminder is None else ()
            except ValueError:
                await self._fail(outbox_id, "invalid_payload")
                return "failed"
            if reminder is not None and not sent_count:
                # Unlike a digest, a reminder is checked and written anew for every attempt.
                message = await compose_reminder(
                    session,
                    self._renderer,
                    reminder,
                    user_id=user.id,
                    locale=user.locale,
                    now=self._now(),
                )
                if message is None:
                    await self._skip(outbox_id)
                    return "skipped"
                chunks = (message,)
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

    async def _skip(self, outbox_id: int) -> None:
        async with self._session_factory() as session:
            async with session.begin():
                outbox = await session.get(NotificationOutbox, outbox_id, with_for_update=True)
                if outbox is not None and outbox.status is DeliveryStatus.PROCESSING:
                    outbox.status = DeliveryStatus.SKIPPED
                    outbox.locked_at = None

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
                        NotificationDelivery.status.not_in(CLOSED_DELIVERY),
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
                            NotificationDelivery.status.not_in(CLOSED_DELIVERY),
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
                next_attempt = now + retry_delay(outbox.attempts, error)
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
                        NotificationDelivery.status.not_in(CLOSED_DELIVERY),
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
                        NotificationDelivery.status.not_in(CLOSED_DELIVERY),
                    )
                    .values(status=DeliveryStatus.FAILED, last_error_code=code[:128])
                )

    async def _block_user(self, user_id: int, code: str) -> None:
        now = self._now()
        async with self._session_factory() as session:
            async with session.begin():
                await disable_recipient(session, user_id, code, now)

    def _now(self) -> datetime:
        return as_utc(self._clock.now(), "Delivery")
