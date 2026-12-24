from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from zoneinfo import ZoneInfo

from terricon_events_bot.application.notifications.gateway import EventButton
from terricon_events_bot.domain.enums import Locale, NotificationType
from terricon_events_bot.domain.event_kinds import KIND_ICONS, event_kind
from terricon_events_bot.localization import LocalizationCatalog

TELEGRAM_TEXT_LIMIT = 4096
_SAFE_TEXT_LIMIT = 4000
_TITLE_LIMIT = 500
# Telegram shows roughly this many characters of an inline button label.
_BUTTON_TITLE_LIMIT = 40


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
class DigestChunk:
    text: str
    delivery_ids: tuple[int, ...]
    buttons: tuple[EventButton, ...] = ()


class DigestRenderer:
    def __init__(
        self,
        localizations: LocalizationCatalog,
        *,
        timezone: ZoneInfo,
        text_limit: int = _SAFE_TEXT_LIMIT,
    ) -> None:
        if text_limit <= 0 or text_limit > TELEGRAM_TEXT_LIMIT:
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
