from __future__ import annotations

from aiogram.types import InlineKeyboardButton

from terricon_events_bot.domain.catalog import (
    CatalogSection,
    CatalogState,
    EventDetails,
    EventLanguage,
)
from terricon_events_bot.domain.enums import (
    Locale,
    TranslationSource,
)
from terricon_events_bot.domain.event_kinds import (
    KIND_ICONS,
    event_kind,
    is_program,
)
from terricon_events_bot.domain.links import registration_link
from terricon_events_bot.infrastructure.models import User
from terricon_events_bot.telegram.callbacks import (
    AttendanceCallback,
    CatalogPageCallback,
    EventAction,
    EventCallback,
)
from terricon_events_bot.telegram.rendering import Screen
from terricon_events_bot.telegram.views.base import TITLE_LIMIT, ViewBase
from terricon_events_bot.telegram.views.text import safe_http_url, split_html_chunks


class EventViews(ViewBase):
    def event_card(
        self,
        user: User,
        state: CatalogState,
        event: EventDetails,
        *,
        page: int,
        previous: tuple[int, int] | None,
        following: tuple[int, int] | None,
        attending: bool | None = None,
    ) -> Screen:
        """Show the event; ``attending`` is None when there is nothing to attend."""
        locale = user.locale
        kind = event_kind(event.event_type)
        program = is_program(event.event_type)
        categories = ", ".join(
            self._text(locale, f"categories.{category.value}") for category in event.categories
        )
        language_names = ", ".join(
            self._language_name(locale, language) for language in event.event_languages
        )
        lines = [f"<b>{self._escape(self._short(event.title, TITLE_LIMIT))}</b>", ""]
        if kind is not None:
            lines.append(
                self._field(
                    locale,
                    "events.kind",
                    self._text(locale, f"kinds.{kind.value}"),
                    KIND_ICONS[kind],
                )
            )
        lines.extend(
            (
                self._field(
                    locale,
                    "events.start" if program else "events.date",
                    self._format_date(event.starts_at),
                    "📅",
                ),
                self._field(
                    locale, "events.format", self._format_name(locale, event.event_format), "💻"
                ),
            )
        )
        # Programs and neconf/hackathon records leave these empty at the source.
        optional = (
            ("events.address", event.address, "📍"),
            ("events.language", language_names, "🗣"),
            ("events.categories", None if program else categories, "🏷"),
        )
        for key, value, icon in optional:
            if value or kind is None:
                lines.append(self._field(locale, key, value, icon))
        if event.translation_source is TranslationSource.MACHINE:
            lines.extend(
                ("", f"🤖 {self._escape(self._text(locale, 'events.machine_translation'))}")
            )
        rows: list[tuple[InlineKeyboardButton, ...]] = [
            (
                self._callback_button(
                    f"📄 {self._text(locale, 'events.description')}",
                    EventCallback(
                        event_id=event.id,
                        action=EventAction.DESCRIPTION,
                        list_page=page,
                    ),
                ),
            )
        ]
        external = self._external_button(locale, state.filters.section, event, program=program)
        if external is not None:
            rows.append((external,))
        if attending is not None:
            label = (
                f"✅ {self._text(locale, 'attendance.unmark')}"
                if attending
                else f"🙋 {self._text(locale, 'attendance.mark')}"
            )
            rows.append(
                (
                    self._callback_button(
                        label,
                        AttendanceCallback(event_id=event.id, going=not attending, list_page=page),
                    ),
                )
            )
        navigation: list[InlineKeyboardButton] = []
        if previous is not None:
            navigation.append(
                self._callback_button(
                    "◀️",
                    EventCallback(
                        event_id=previous[0],
                        action=EventAction.CARD,
                        list_page=previous[1],
                    ),
                )
            )
        navigation.append(
            self._callback_button(
                f"📋 {self._text(locale, 'events.list_back')}",
                CatalogPageCallback(page=page),
            )
        )
        if following is not None:
            navigation.append(
                self._callback_button(
                    "▶️",
                    EventCallback(
                        event_id=following[0],
                        action=EventAction.CARD,
                        list_page=following[1],
                    ),
                )
            )
        rows.append(tuple(navigation))
        poster = safe_http_url(event.poster_url) if user.event_posters_enabled else None
        return Screen(text="\n".join(lines), keyboard=self._keyboard(rows), image=poster)

    def description(
        self, user: User, event: EventDetails, *, list_page: int, content_page: int
    ) -> Screen:
        locale = user.locale
        chunks = split_html_chunks(event.description or self._text(locale, "common.unavailable"))
        selected_page = min(max(content_page, 1), len(chunks))
        lines = [
            f"<b>{self._escape(self._short(event.title, TITLE_LIMIT))}</b>",
            "",
            chunks[selected_page - 1],
        ]
        if event.audience:
            lines.extend(("", self._field(locale, "events.audience", event.audience)))
        if event.speaker:
            lines.append(self._field(locale, "events.speaker", event.speaker))
        if event.translation_source is TranslationSource.MACHINE:
            lines.extend(
                ("", f"🤖 {self._escape(self._text(locale, 'events.machine_translation'))}")
            )

        rows: list[tuple[InlineKeyboardButton, ...]] = []
        pagination = self._pagination_row(
            selected_page,
            len(chunks),
            lambda number: EventCallback(
                event_id=event.id,
                action=EventAction.DESCRIPTION,
                list_page=list_page,
                content_page=number,
            ),
        )
        if pagination:
            rows.append(pagination)
        rows.append(
            (
                self._callback_button(
                    f"⬅️ {self._text(locale, 'events.card_back')}",
                    EventCallback(
                        event_id=event.id,
                        action=EventAction.CARD,
                        list_page=list_page,
                    ),
                ),
            )
        )
        return Screen(text="\n".join(lines), keyboard=self._keyboard(rows))

    def event_unavailable(self, user: User) -> Screen:
        return Screen(
            text=self._escape(self._text(user.locale, "notifications.cancelled")),
            keyboard=self._keyboard(((self._menu_button(user.locale),),)),
        )

    def _external_button(
        self,
        locale: Locale,
        section: CatalogSection,
        event: EventDetails,
        *,
        program: bool = False,
    ) -> InlineKeyboardButton | None:
        if section is CatalogSection.UPCOMING:
            url = registration_link(event.registration_url, event.details_url)
            key, icon = ("programs.apply" if program else "events.registration"), "📝"
            if url is None:
                # The source closes registration early for streamed events and
                # publishes only the broadcast link.
                url = safe_http_url(event.recording_url)
                key, icon = "events.details", "🔗"
        else:
            recording = safe_http_url(event.recording_url)
            url = recording or safe_http_url(event.details_url, keep_fragment=True)
            key, icon = ("events.recording", "🎬") if recording else ("events.details", "🔗")
        if url is None:
            return None
        return InlineKeyboardButton(text=f"{icon} {self._text(locale, key)}", url=url)

    def _language_name(self, locale: Locale, value: str) -> str:
        normalized = value.strip().lower()
        if normalized in {language.value for language in EventLanguage}:
            return self._text(locale, f"languages.{normalized}")
        return self._short(value, 32)
