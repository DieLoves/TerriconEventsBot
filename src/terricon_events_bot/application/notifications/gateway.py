"""What the application needs from Telegram to deliver a message, and when it tries again."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import timedelta
from typing import Protocol

# An unexpected error may come after Telegram has accepted the message, so a delivery gets
# one more attempt after it, not an endless series of copies.
UNEXPECTED_ERROR = "unexpected_error"
UNEXPECTED_ERROR_DELAY = timedelta(minutes=5)


@dataclass(frozen=True, slots=True)
class EventButton:
    """Inline button under a digest message that opens the event card in the bot."""

    event_id: int
    label: str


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


def retry_delay(attempts: int, error: TelegramSendError) -> timedelta:
    backoff = timedelta(seconds=min(30 * (2 ** min(attempts - 1, 7)), 3600))
    return max(backoff, error.retry_after or timedelta())
