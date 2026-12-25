from __future__ import annotations

from aiogram.types import InlineKeyboardButton

from terricon_events_bot.domain.enums import Locale
from terricon_events_bot.infrastructure.models import User
from terricon_events_bot.telegram.callbacks import (
    ChooseLocaleCallback,
    ContinueOnboardingCallback,
    NavigationCallback,
    NavigationView,
)
from terricon_events_bot.telegram.rendering import Screen
from terricon_events_bot.telegram.views.base import ViewBase

OFFICIAL_SITE_URL = "https://terricon.kz/"
_MENU_ROWS = (
    (
        ("menu.events", NavigationView.EVENTS, "🗓"),
        ("menu.programs", NavigationView.PROGRAMS, "🚀"),
    ),
    (
        ("menu.my_events", NavigationView.MY_EVENTS, "🙋"),
        ("menu.search", NavigationView.SEARCH, "🔎"),
    ),
    (
        ("menu.subscriptions", NavigationView.SUBSCRIPTIONS, "🔔"),
        ("menu.settings", NavigationView.SETTINGS, "⚙️"),
    ),
    (
        ("menu.feedback", NavigationView.FEEDBACK, "💬"),
        ("menu.about", NavigationView.ABOUT, "ℹ️"),  # noqa: RUF001
    ),
)


class MenuViews(ViewBase):
    def onboarding_language(self) -> Screen:
        keyboard = self._keyboard(
            (
                (
                    self._callback_button("Русский", ChooseLocaleCallback(locale=Locale.RU)),
                    self._callback_button("Қазақша", ChooseLocaleCallback(locale=Locale.KZ)),
                ),
            )
        )
        # The interface language is unknown yet, so the prompt is bilingual.
        prompt = "\n".join(
            self._escape(self._text(locale, "onboarding.choose_language"))
            for locale in (Locale.RU, Locale.KZ)
        )
        return Screen(text=prompt, keyboard=keyboard)

    def onboarding_intro(self, locale: Locale) -> Screen:
        return Screen(
            text=self._escape(self._text(locale, "onboarding.intro")),
            keyboard=self._keyboard(
                (
                    (
                        self._callback_button(
                            self._text(locale, "common.continue"),
                            ContinueOnboardingCallback(),
                        ),
                    ),
                )
            ),
        )

    def main_menu(self, user: User) -> Screen:
        locale = user.locale
        rows = tuple(
            tuple(
                self._callback_button(
                    f"{icon} {self._text(locale, key)}", NavigationCallback(view=view)
                )
                for key, view, icon in row
            )
            for row in _MENU_ROWS
        )
        return Screen(
            text=(
                f"<b>{self._escape(self._text(locale, 'menu.title'))}</b>\n"
                f"{self._escape(self._text(locale, 'menu.subtitle'))}"
            ),
            keyboard=self._keyboard(rows),
            image=self._assets.main(locale) if user.menu_images_enabled else None,
        )

    def about(self, user: User) -> Screen:
        locale = user.locale
        return Screen(
            text=self._escape(self._text(locale, "about.text")),
            keyboard=self._keyboard(
                (
                    (
                        InlineKeyboardButton(
                            text=f"🌐 {self._text(locale, 'about.official_site')}",
                            url=OFFICIAL_SITE_URL,
                        ),
                    ),
                    (self._menu_button(locale),),
                )
            ),
        )

    def invalid_action(self, user: User) -> Screen:
        return Screen(
            text=self._escape(self._text(user.locale, "errors.invalid_action")),
            keyboard=self._keyboard(((self._menu_button(user.locale),),)),
        )
