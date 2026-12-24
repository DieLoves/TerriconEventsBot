from __future__ import annotations

import html
from collections.abc import Callable, Iterable, Sequence
from datetime import datetime
from zoneinfo import ZoneInfo

from aiogram.filters.callback_data import CallbackData
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from terricon_events_bot.domain.catalog import CatalogSection
from terricon_events_bot.domain.enums import (
    EventFormat,
    Locale,
)
from terricon_events_bot.infrastructure.assets import AssetResolver
from terricon_events_bot.localization import LocalizationCatalog
from terricon_events_bot.telegram.callbacks import (
    NavigationCallback,
    NavigationView,
    NoopCallback,
)

TITLE_LIMIT = 180
_SECTION_ICONS = {CatalogSection.UPCOMING: "🗓", CatalogSection.ARCHIVE: "📦"}


class ViewBase:
    """Texts, formatting and buttons shared by the screens."""

    def __init__(
        self,
        localizations: LocalizationCatalog,
        assets: AssetResolver,
        *,
        timezone: ZoneInfo,
    ) -> None:
        self._localizations = localizations
        self._assets = assets
        self._timezone = timezone

    @staticmethod
    def _keyboard(
        rows: Iterable[Sequence[InlineKeyboardButton]],
    ) -> InlineKeyboardMarkup:
        return InlineKeyboardMarkup(inline_keyboard=[list(row) for row in rows])

    @staticmethod
    def _callback_button(text: str, callback: CallbackData) -> InlineKeyboardButton:
        return InlineKeyboardButton(text=text, callback_data=callback.pack())

    def _menu_button(self, locale: Locale) -> InlineKeyboardButton:
        return self._callback_button(
            f"🏠 {self._text(locale, 'common.menu')}", NavigationCallback(view=NavigationView.MENU)
        )

    def _back_row(self, locale: Locale, view: NavigationView) -> tuple[InlineKeyboardButton, ...]:
        return (
            self._callback_button(
                f"⬅️ {self._text(locale, 'common.back')}", NavigationCallback(view=view)
            ),
        )

    def _pagination_row(
        self, current: int, total: int, target: Callable[[int], CallbackData]
    ) -> tuple[InlineKeyboardButton, ...]:
        if total <= 1:
            return ()
        row: list[InlineKeyboardButton] = []
        if current > 1:
            row.append(self._callback_button("◀️", target(current - 1)))
        row.append(self._callback_button(f"{current}/{total}", NoopCallback()))
        if current < total:
            row.append(self._callback_button("▶️", target(current + 1)))
        return tuple(row)

    def _text(self, locale: Locale, key: str) -> str:
        return self._localizations.get(locale, key)

    def _field(self, locale: Locale, key: str, value: str | None, icon: str | None = None) -> str:
        content = value or self._text(locale, "common.unavailable")
        label = self._escape(self._text(locale, key))
        prefix = f"{icon} " if icon else ""
        return f"{prefix}<b>{label}:</b> {self._escape(self._short(content, 300))}"

    def _format_date(self, value: datetime) -> str:
        return value.astimezone(self._timezone).strftime("%d.%m.%Y %H:%M")

    def _format_name(self, locale: Locale, value: EventFormat) -> str:
        return self._text(locale, f"formats.{value.value}")

    def _section_title(self, locale: Locale, section: CatalogSection) -> str:
        key = "events.upcoming" if section is CatalogSection.UPCOMING else "events.archive"
        return f"{_SECTION_ICONS[section]} {self._text(locale, key)}"

    @staticmethod
    def _selected(text: str, selected: bool) -> str:
        return f"✓ {text}" if selected else text

    @staticmethod
    def _short(value: str, limit: int) -> str:
        normalized = " ".join(value.split())
        if len(normalized) <= limit:
            return normalized
        return f"{normalized[: limit - 1].rstrip()}…"

    @staticmethod
    def _escape(value: str) -> str:
        return html.escape(value, quote=False)
