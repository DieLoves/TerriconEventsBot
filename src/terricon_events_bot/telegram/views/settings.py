from __future__ import annotations

from aiogram.types import InlineKeyboardButton

from terricon_events_bot.application.subscriptions import SubscriptionSummary
from terricon_events_bot.domain.enums import (
    CategorySlug,
    Locale,
)
from terricon_events_bot.infrastructure.models import User
from terricon_events_bot.telegram.callbacks import (
    DeleteProfileCallback,
    NavigationCallback,
    NavigationView,
    SettingLocaleCallback,
    SettingToggleCallback,
    SubscriptionAllCallback,
    SubscriptionCategoryCallback,
    SubscriptionProgramsCallback,
    ToggleSetting,
)
from terricon_events_bot.telegram.rendering import Screen
from terricon_events_bot.telegram.views.base import ViewBase


class SettingsViews(ViewBase):
    def settings(self, user: User) -> Screen:
        locale = user.locale
        enabled = self._text(locale, "settings.enabled")
        disabled = self._text(locale, "settings.disabled")
        return Screen(
            text=(
                f"<b>{self._escape(self._text(locale, 'settings.title'))}</b>\n\n"
                f"{self._escape(self._text(locale, 'settings.language'))}: "
                f"{self._escape(self._text(locale, f'languages.{locale.value}'))}"
            ),
            keyboard=self._keyboard(
                (
                    (
                        self._callback_button(
                            self._selected("Русский", locale is Locale.RU),
                            SettingLocaleCallback(locale=Locale.RU),
                        ),
                        self._callback_button(
                            self._selected("Қазақша", locale is Locale.KZ),
                            SettingLocaleCallback(locale=Locale.KZ),
                        ),
                    ),
                    (
                        self._callback_button(
                            f"{self._text(locale, 'settings.menu_images')}: "
                            f"{enabled if user.menu_images_enabled else disabled}",
                            SettingToggleCallback(setting=ToggleSetting.MENU_IMAGES),
                        ),
                    ),
                    (
                        self._callback_button(
                            f"{self._text(locale, 'settings.event_posters')}: "
                            f"{enabled if user.event_posters_enabled else disabled}",
                            SettingToggleCallback(setting=ToggleSetting.EVENT_POSTERS),
                        ),
                    ),
                    (
                        self._callback_button(
                            f"🔒 {self._text(locale, 'settings.privacy')}",
                            NavigationCallback(view=NavigationView.PRIVACY),
                        ),
                    ),
                    (self._menu_button(locale),),
                )
            ),
        )

    def subscriptions(self, user: User, summary: SubscriptionSummary) -> Screen:
        locale = user.locale
        if summary.subscribe_all:
            body = f"• {self._escape(self._text(locale, 'subscriptions.all_events'))}"
        elif summary.categories:
            body = "\n".join(
                f"• {self._escape(self._text(locale, f'categories.{category.value}'))}"
                for category in summary.categories
            )
        else:
            body = ""
        if summary.programs:
            programs_line = f"• 🚀 {self._escape(self._text(locale, 'subscriptions.programs'))}"
            body = f"{body}\n{programs_line}" if body else programs_line
        if not body:
            body = self._escape(self._text(locale, "subscriptions.none"))
        selected = set(summary.categories)
        rows: list[tuple[InlineKeyboardButton, ...]] = [
            (
                self._callback_button(
                    self._selected(
                        self._text(locale, "subscriptions.all_events"),
                        summary.subscribe_all,
                    ),
                    SubscriptionAllCallback(),
                ),
            )
        ]
        rows.extend(
            (
                self._callback_button(
                    self._selected(
                        self._text(locale, f"categories.{category.value}"),
                        category in selected,
                    ),
                    SubscriptionCategoryCallback(category=category),
                ),
            )
            for category in CategorySlug
        )
        rows.append(
            (
                self._callback_button(
                    self._selected(
                        f"🚀 {self._text(locale, 'subscriptions.programs')}", summary.programs
                    ),
                    SubscriptionProgramsCallback(),
                ),
            )
        )
        rows.append((self._menu_button(locale),))
        return Screen(
            text=(
                f"<b>{self._escape(self._text(locale, 'subscriptions.title'))}</b>\n"
                f"{self._escape(self._text(locale, 'subscriptions.hint'))}\n"
                f"{self._escape(self._text(locale, 'subscriptions.programs_hint'))}\n\n"
                f"<b>{self._escape(self._text(locale, 'subscriptions.current'))}:</b>\n{body}"
            ),
            keyboard=self._keyboard(rows),
        )

    def privacy(self, user: User, *, warning: bool = False) -> Screen:
        locale = user.locale
        rows: tuple[tuple[InlineKeyboardButton, ...], ...]
        if warning:
            text = self._escape(self._text(locale, "privacy.delete_warning"))
            rows = (
                (
                    self._callback_button(
                        f"🗑 {self._text(locale, 'privacy.delete_confirm')}",
                        DeleteProfileCallback(),
                    ),
                ),
                (
                    self._callback_button(
                        self._text(locale, "common.cancel"),
                        NavigationCallback(view=NavigationView.PRIVACY),
                    ),
                ),
            )
        else:
            text = (
                f"<b>{self._escape(self._text(locale, 'privacy.title'))}</b>\n\n"
                f"{self._escape(self._text(locale, 'privacy.details'))}"
            )
            rows = (
                (
                    self._callback_button(
                        f"🗑 {self._text(locale, 'privacy.delete_profile')}",
                        NavigationCallback(view=NavigationView.PRIVACY_WARNING),
                    ),
                ),
                self._back_row(locale, NavigationView.SETTINGS),
            )
        return Screen(text=text, keyboard=self._keyboard(rows))

    def profile_deleted(self, user: User) -> Screen:
        locale = user.locale
        return Screen(
            text=self._escape(self._text(locale, "privacy.deleted")),
            keyboard=self._keyboard(
                (
                    (
                        self._callback_button(
                            f"▶️ {self._text(locale, 'privacy.restart')}",
                            NavigationCallback(view=NavigationView.MENU),
                        ),
                    ),
                )
            ),
        )
