from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from zoneinfo import ZoneInfo

from terricon_events_bot.application.notifications.changes import (
    VisibleChanges,
    visible_changes,
)
from terricon_events_bot.application.notifications.gateway import EventButton
from terricon_events_bot.domain.enums import EventFormat, Locale, NotificationType, ReminderKind
from terricon_events_bot.domain.event_kinds import KIND_ICONS, event_kind
from terricon_events_bot.localization import LocalizationCatalog

TELEGRAM_TEXT_LIMIT = 4096
_SAFE_TEXT_LIMIT = 4000
_TITLE_LIMIT = 500
# An old and a new value have to fit next to the rest of the entry.
_CHANGED_VALUE_LIMIT = 200
# Telegram shows roughly this many characters of an inline button label.
_BUTTON_TITLE_LIMIT = 40


@dataclass(frozen=True, slots=True)
class DigestEntry:
    event_id: int
    delivery_ids: tuple[int, ...]
    notification_type: NotificationType
    title: str
    starts_at: datetime
    url: str | None = None
    event_type: str | None = None
    # Merged {field: {"old": ..., "new": ...}}, see merge_diffs.
    changes: Mapping[str, Mapping[str, object]] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class ReminderEntry:
    event_id: int
    kind: ReminderKind
    title: str
    starts_at: datetime
    event_format: EventFormat
    address: str | None = None
    url: str | None = None
    event_type: str | None = None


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

    def render_reminder(self, entry: ReminderEntry, locale: Locale, now: datetime) -> DigestChunk:
        local = entry.starts_at.astimezone(self._timezone)
        today = local.date() == now.astimezone(self._timezone).date()
        day = self._text(locale, "reminders.today" if today else "reminders.tomorrow")
        lines = [
            f"⏰ {self._text(locale, f'reminders.{entry.kind.value}')}: "
            f"{day}, {local.strftime('%H:%M')}",
            "",
            f"• {self._title(entry.title, entry.event_type, locale)}",
            f"📅 {self._date(entry.starts_at)}",
        ]
        if entry.event_format is not EventFormat.UNKNOWN:
            lines.append(f"💻 {self._text(locale, f'formats.{entry.event_format.value}')}")
        if entry.address is not None:
            lines.append(f"📍 {_shorten(' '.join(entry.address.split()), _TITLE_LIMIT)}")
        if entry.url is not None:
            lines.append(f"🔗 {entry.url}")
        text = _truncate_telegram("\n".join(lines), self._text_limit)
        label = f"📋 {self._text(locale, 'notifications.open_event')}"
        return DigestChunk(text, (), (EventButton(entry.event_id, label),))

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
            title = _shorten(" ".join(item.title.split()), _BUTTON_TITLE_LIMIT)
            buttons.append(EventButton(item.event_id, f"📋 {title}"))
        return tuple(buttons)

    def _entry_text(self, entry: DigestEntry, locale: Locale) -> str:
        title = self._title(entry.title, entry.event_type, locale)
        if entry.notification_type is NotificationType.CANCELLATION:
            lines = [f"• {title}", f"📅 {self._date(entry.starts_at)}"]
            lines.append(f"❌ {self._text(locale, 'notifications.cancelled')}")
            return "\n".join(lines)
        changes = visible_changes(entry.changes, locale)
        date = (
            self._changed_date(*changes.starts_at)
            if changes.starts_at is not None
            else self._date(entry.starts_at)
        )
        lines = [f"• {title}", f"📅 {date}", *self._change_lines(changes, locale)]
        if entry.url is not None:
            lines.append(f"🔗 {entry.url}")
        return "\n".join(lines)

    def _title(self, value: str, event_type: str | None, locale: Locale) -> str:
        title = " ".join(value.split())[:_TITLE_LIMIT]
        kind = event_kind(event_type)
        if kind is None:
            return title
        return f"{KIND_ICONS[kind]} {self._text(locale, f'kinds.{kind.value}')}: {title}"

    def _change_lines(self, changes: VisibleChanges, locale: Locale) -> list[str]:
        lines: list[str] = []
        if changes.event_format is not None:
            old, new = (
                self._text(locale, f"formats.{item.value}") for item in changes.event_format
            )
            lines.append(f"💻 {self._text(locale, 'events.format')}: {old} → {new}")
        if changes.address is not None:
            old, new = (
                _shorten(item, _CHANGED_VALUE_LIMIT)
                if item is not None
                else self._text(locale, "notifications.no_address")
                for item in changes.address
            )
            lines.append(f"📍 {self._text(locale, 'events.address')}: {old} → {new}")
        if changes.title is not None:
            old, new = (_shorten(item, _CHANGED_VALUE_LIMIT) for item in changes.title)
            lines.append(f"✏️ {self._text(locale, 'notifications.event_title')}: {old} → {new}")
        if changes.registration_url:
            lines.append(f"📝 {self._text(locale, 'notifications.registration_changed')}")
        if changes.available_again:
            lines.append(f"✅ {self._text(locale, 'notifications.available_again')}")
        return lines

    def _date(self, value: datetime) -> str:
        return value.astimezone(self._timezone).strftime("%d.%m.%Y %H:%M")

    def _changed_date(self, old: datetime, new: datetime) -> str:
        old, new = old.astimezone(self._timezone), new.astimezone(self._timezone)
        pattern = "%d.%m %H:%M" if old.year == new.year else "%d.%m.%Y %H:%M"
        return f"{old.strftime(pattern)} → {new.strftime(pattern)}"

    def _text(self, locale: Locale, key: str) -> str:
        return self._localizations.get(locale, key)


def _shorten(value: str, limit: int) -> str:
    return value if len(value) <= limit else f"{value[: limit - 1].rstrip()}…"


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
