from __future__ import annotations

from pathlib import Path

from aiogram.types import InlineKeyboardButton

from terricon_events_bot.domain.catalog import (
    CatalogFilter,
    CatalogPage,
    CatalogPeriod,
    CatalogScope,
    CatalogSection,
    CatalogState,
    EventLanguage,
)
from terricon_events_bot.domain.enums import (
    CategorySlug,
    EventFormat,
    Locale,
)
from terricon_events_bot.domain.event_kinds import (
    KIND_ICONS,
    PROGRAM_KINDS,
    EventKind,
    event_kind,
)
from terricon_events_bot.infrastructure.models import User
from terricon_events_bot.telegram.callbacks import (
    CatalogAllCallback,
    CatalogCategoryCallback,
    CatalogFormatAllCallback,
    CatalogFormatCallback,
    CatalogLanguageAllCallback,
    CatalogLanguageCallback,
    CatalogPageCallback,
    CatalogPeriodCallback,
    CatalogResetCallback,
    CatalogSectionCallback,
    EventAction,
    EventCallback,
    NavigationCallback,
    NavigationView,
    ProgramKindAllCallback,
    ProgramKindCallback,
)
from terricon_events_bot.telegram.rendering import Screen
from terricon_events_bot.telegram.views.base import TITLE_LIMIT, ViewBase

_BUTTON_TEXT_LIMIT = 60
_PROGRAM_KIND_KEYS = {
    EventKind.ACCELERATOR: "programs.accelerators",
    EventKind.INCUBATOR: "programs.incubators",
    EventKind.COURSE: "programs.courses",
}


class CatalogViews(ViewBase):
    def categories(self, user: User, state: CatalogState) -> Screen:
        locale = user.locale
        current = state.filters.category
        rows: list[tuple[InlineKeyboardButton, ...]] = [
            (
                self._callback_button(
                    self._selected(self._text(locale, "events.all_categories"), current is None),
                    CatalogAllCallback(),
                ),
            )
        ]
        rows.extend(
            (
                self._callback_button(
                    self._selected(
                        self._text(locale, f"categories.{category.value}"),
                        category is current,
                    ),
                    CatalogCategoryCallback(category=category),
                ),
            )
            for category in CategorySlug
        )
        rows.append(self._list_back_row(locale, state.page))
        return Screen(
            text=(
                f"<b>{self._escape(self._text(locale, 'events.category'))}</b>\n"
                f"{self._escape(self._text(locale, 'events.category_hint'))}"
            ),
            keyboard=self._keyboard(rows),
        )

    def catalog_list(self, user: User, state: CatalogState, page: CatalogPage) -> Screen:
        if state.filters.scope is CatalogScope.PROGRAMS:
            return self._programs_list(user, state, page)
        if state.filters.scope is CatalogScope.ATTENDING:
            return self._my_events_list(user, page)
        if state.filters.scope is CatalogScope.SEARCH:
            return self._search_list(user, state.filters, page)
        locale = user.locale
        filters = state.filters
        lines = [
            f"<b>{self._escape(self._section_title(locale, filters.section))}</b> · "
            f"{self._escape(self._category_name(locale, filters.category))}",
            f"🔎 {self._escape(self._filter_summary(locale, filters))}",
        ]
        if page.stale:
            lines.extend(("", f"⚠️ {self._escape(self._text(locale, 'common.stale_data'))}"))
        if not page.items:
            lines.extend(("", self._escape(self._text(locale, self._empty_key(filters)))))
        else:
            lines.extend(self._list_items(locale, page))

        rows = self._list_rows(page)
        if not page.items and self._filters_narrowed(filters):
            rows.append(
                (
                    self._callback_button(
                        f"♻️ {self._text(locale, 'events.reset_filters')}",
                        CatalogResetCallback(view=NavigationView.EVENTS),
                    ),
                )
            )
        other_section = (
            CatalogSection.ARCHIVE
            if filters.section is CatalogSection.UPCOMING
            else CatalogSection.UPCOMING
        )
        rows.extend(
            (
                (
                    self._callback_button(
                        f"🗂 {self._text(locale, 'events.category')}",
                        NavigationCallback(view=NavigationView.CATEGORIES),
                    ),
                    self._callback_button(
                        f"🔎 {self._text(locale, 'filters.title')}",
                        NavigationCallback(view=NavigationView.FILTERS),
                    ),
                ),
                (
                    self._callback_button(
                        self._section_title(locale, other_section),
                        CatalogSectionCallback(section=other_section),
                    ),
                    self._menu_button(locale),
                ),
            )
        )
        image: Path | None = None
        if user.menu_images_enabled and filters.category is not None:
            image = self._assets.category(locale, filters.category)
        return Screen(text="\n".join(lines), keyboard=self._keyboard(rows), image=image)

    def _empty_key(self, filters: CatalogFilter) -> str:
        if self._filters_narrowed(filters) or filters.category is not None:
            return "events.empty"
        if filters.section is CatalogSection.UPCOMING:
            return "events.empty_upcoming"
        return "events.empty_archive"

    def _programs_list(self, user: User, state: CatalogState, page: CatalogPage) -> Screen:
        locale = user.locale
        filters = state.filters
        kind_name = (
            self._text(locale, _PROGRAM_KIND_KEYS[filters.program_kind])
            if filters.program_kind is not None
            else self._text(locale, "programs.all_kinds")
        )
        lines = [
            f"<b>🚀 {self._escape(self._text(locale, 'programs.title'))}</b> · "
            f"{self._escape(self._section_title(locale, filters.section))} · "
            f"{self._escape(kind_name)}",
            self._escape(self._text(locale, "programs.hint")),
        ]
        if page.stale:
            lines.extend(("", f"⚠️ {self._escape(self._text(locale, 'common.stale_data'))}"))
        if not page.items:
            lines.extend(("", self._escape(self._text(locale, "programs.empty"))))
        else:
            lines.extend(self._list_items(locale, page))
        rows = self._list_rows(page)
        kinds = [
            self._callback_button(
                self._selected(
                    self._text(locale, "programs.all_kinds"), filters.program_kind is None
                ),
                ProgramKindAllCallback(),
            ),
            *(
                self._callback_button(
                    self._selected(
                        f"{KIND_ICONS[kind]} {self._text(locale, _PROGRAM_KIND_KEYS[kind])}",
                        filters.program_kind is kind,
                    ),
                    ProgramKindCallback(kind=kind),
                )
                for kind in PROGRAM_KINDS
            ),
        ]
        rows.extend((tuple(kinds[:2]), tuple(kinds[2:])))
        other_section = (
            CatalogSection.ARCHIVE
            if filters.section is CatalogSection.UPCOMING
            else CatalogSection.UPCOMING
        )
        rows.append(
            (
                self._callback_button(
                    self._section_title(locale, other_section),
                    CatalogSectionCallback(section=other_section),
                ),
                self._menu_button(locale),
            )
        )
        return Screen(text="\n".join(lines), keyboard=self._keyboard(rows))

    def _my_events_list(self, user: User, page: CatalogPage) -> Screen:
        locale = user.locale
        lines = [
            f"<b>🙋 {self._escape(self._text(locale, 'attendance.title'))}</b>",
            self._escape(self._text(locale, "attendance.hint")),
        ]
        if page.stale:
            lines.extend(("", f"⚠️ {self._escape(self._text(locale, 'common.stale_data'))}"))
        if not page.items:
            lines.extend(("", self._escape(self._text(locale, "attendance.empty"))))
        else:
            lines.extend(self._list_items(locale, page))
        rows = self._list_rows(page)
        rows.append(
            (
                self._callback_button(
                    f"🗓 {self._text(locale, 'menu.events')}",
                    NavigationCallback(view=NavigationView.EVENTS),
                ),
                self._menu_button(locale),
            )
        )
        return Screen(text="\n".join(lines), keyboard=self._keyboard(rows))

    def search_prompt(self, user: User) -> Screen:
        return self._search_question(user, self._text(user.locale, "search.prompt"))

    def search_empty(self, user: User, filters: CatalogFilter) -> Screen:
        return self._search_question(
            user, self._text(user.locale, "search.empty"), query=filters.query
        )

    def _search_question(self, user: User, text: str, *, query: str | None = None) -> Screen:
        cancel = self._callback_button(
            self._text(user.locale, "common.cancel"), NavigationCallback(view=NavigationView.MENU)
        )
        return Screen(
            text=f"{self._search_title(user.locale, query)}\n{self._escape(text)}",
            keyboard=self._keyboard(((cancel,),)),
        )

    def _search_list(self, user: User, filters: CatalogFilter, page: CatalogPage) -> Screen:
        # Even an empty list does not ask for text: the search mode is off here.
        locale = user.locale
        lines = [
            self._search_title(locale, filters.query),
            f"{self._escape(self._text(locale, 'search.found'))}: {page.total}",
        ]
        if page.stale:
            lines.extend(("", f"⚠️ {self._escape(self._text(locale, 'common.stale_data'))}"))
        lines.extend(self._list_items(locale, page))
        rows = self._list_rows(page)
        rows.append(
            (
                self._callback_button(
                    f"🔎 {self._text(locale, 'search.again')}",
                    NavigationCallback(view=NavigationView.SEARCH),
                ),
                self._menu_button(locale),
            )
        )
        return Screen(text="\n".join(lines), keyboard=self._keyboard(rows))

    def _search_title(self, locale: Locale, query: str | None) -> str:
        title = f"<b>🔎 {self._escape(self._text(locale, 'search.title'))}</b>"
        return f"{title} · «{self._escape(query)}»" if query is not None else title

    def _list_items(self, locale: Locale, page: CatalogPage) -> list[str]:
        items: list[str] = []
        for index, event in enumerate(page.items, start=1):
            kind = event_kind(event.event_type)
            badge = (
                f"{KIND_ICONS[kind]} {self._escape(self._text(locale, f'kinds.{kind.value}'))} · "
                if kind is not None
                else ""
            )
            items.append(
                f"\n<b>{index}.</b> {self._escape(self._short(event.title, TITLE_LIMIT))}\n"
                f"{badge}📅 {self._escape(self._format_date(event.starts_at))} · "
                f"{self._escape(self._format_name(locale, event.event_format))}"
            )
        return items

    def _list_rows(self, page: CatalogPage) -> list[tuple[InlineKeyboardButton, ...]]:
        rows: list[tuple[InlineKeyboardButton, ...]] = [
            (
                self._callback_button(
                    f"{index}. {self._short(event.title, _BUTTON_TEXT_LIMIT)}",
                    EventCallback(
                        event_id=event.id,
                        action=EventAction.CARD,
                        list_page=page.page,
                    ),
                ),
            )
            for index, event in enumerate(page.items, start=1)
        ]
        pagination = self._pagination_row(
            page.page,
            page.pages,
            lambda number: CatalogPageCallback(page=number),
        )
        if pagination:
            rows.append(pagination)
        return rows

    def filters(self, user: User, state: CatalogState) -> Screen:
        locale = user.locale
        filters = state.filters
        allowed_periods = (
            (CatalogPeriod.TODAY, CatalogPeriod.DAYS_7, CatalogPeriod.DAYS_30, CatalogPeriod.ALL)
            if filters.section is CatalogSection.UPCOMING
            else (CatalogPeriod.DAYS_30, CatalogPeriod.MONTHS_3, CatalogPeriod.ALL)
        )
        rows: list[tuple[InlineKeyboardButton, ...]] = [
            tuple(
                self._callback_button(
                    self._selected(
                        self._period_name(locale, filters.section, period),
                        period is filters.period,
                    ),
                    CatalogPeriodCallback(period=period),
                )
                for period in allowed_periods
            ),
            (
                self._callback_button(
                    self._selected(
                        self._text(locale, "filters.format_all"),
                        filters.event_format is None,
                    ),
                    CatalogFormatAllCallback(),
                ),
            ),
            tuple(
                self._callback_button(
                    self._selected(
                        self._format_name(locale, event_format),
                        filters.event_format is event_format,
                    ),
                    CatalogFormatCallback(event_format=event_format),
                )
                for event_format in (EventFormat.ONLINE, EventFormat.OFFLINE, EventFormat.HYBRID)
            ),
            (
                self._callback_button(
                    self._selected(
                        self._text(locale, "filters.language_all"),
                        filters.language is None,
                    ),
                    CatalogLanguageAllCallback(),
                ),
            ),
            tuple(
                self._callback_button(
                    self._selected(
                        self._text(locale, f"languages.{language.value}"),
                        filters.language is language,
                    ),
                    CatalogLanguageCallback(language=language),
                )
                for language in EventLanguage
            ),
        ]
        if self._filters_narrowed(filters):
            rows.append(
                (
                    self._callback_button(
                        f"♻️ {self._text(locale, 'events.reset_filters')}",
                        CatalogResetCallback(view=NavigationView.FILTERS),
                    ),
                )
            )
        rows.append(
            (
                self._callback_button(
                    f"✅ {self._text(locale, 'filters.show')}",
                    CatalogPageCallback(page=state.page),
                ),
            )
        )
        return Screen(
            text=(
                f"<b>{self._escape(self._text(locale, 'filters.title'))}</b> · "
                f"{self._escape(self._section_title(locale, filters.section))}\n"
                f"{self._escape(self._text(locale, 'filters.hint'))}"
            ),
            keyboard=self._keyboard(rows),
        )

    def _list_back_row(self, locale: Locale, page: int) -> tuple[InlineKeyboardButton, ...]:
        return (
            self._callback_button(
                f"⬅️ {self._text(locale, 'events.list_back')}", CatalogPageCallback(page=page)
            ),
        )

    def _category_name(self, locale: Locale, category: CategorySlug | None) -> str:
        if category is None:
            return self._text(locale, "events.all_categories")
        return self._text(locale, f"categories.{category.value}")

    def _filter_summary(self, locale: Locale, filters: CatalogFilter) -> str:
        event_format = (
            self._format_name(locale, filters.event_format)
            if filters.event_format is not None
            else self._text(locale, "filters.format_all")
        )
        language = (
            self._text(locale, f"languages.{filters.language.value}")
            if filters.language is not None
            else self._text(locale, "filters.language_all")
        )
        return " · ".join(
            (self._period_name(locale, filters.section, filters.period), event_format, language)
        )

    @staticmethod
    def _filters_narrowed(filters: CatalogFilter) -> bool:
        return (
            filters.period is not CatalogPeriod.ALL
            or filters.event_format is not None
            or filters.language is not None
        )

    def _period_name(self, locale: Locale, section: CatalogSection, period: CatalogPeriod) -> str:
        if period is CatalogPeriod.TODAY:
            return self._text(locale, "filters.today")
        if period is CatalogPeriod.DAYS_7:
            return self._text(locale, "filters.seven_days")
        if period is CatalogPeriod.DAYS_30:
            return self._text(locale, "filters.thirty_days")
        if period is CatalogPeriod.MONTHS_3:
            return self._text(locale, "filters.three_months")
        return (
            self._text(locale, "filters.any_date")
            if section is CatalogSection.UPCOMING
            else self._text(locale, "filters.all_time")
        )
