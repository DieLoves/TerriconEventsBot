from __future__ import annotations

from terricon_events_bot.application.feedback import FeedbackDraft
from terricon_events_bot.domain.enums import FeedbackKind
from terricon_events_bot.infrastructure.models import User
from terricon_events_bot.telegram.callbacks import (
    FeedbackAction,
    FeedbackActionCallback,
    FeedbackKindCallback,
)
from terricon_events_bot.telegram.rendering import Screen
from terricon_events_bot.telegram.views.base import ViewBase
from terricon_events_bot.telegram.views.text import split_html_chunks

_SCREEN_TEXT_LIMIT = 4096
_FEEDBACK_KIND_ICONS = {
    FeedbackKind.ERROR: "🐞",
    FeedbackKind.IDEA: "💡",
    FeedbackKind.OTHER: "✉️",
}


class FeedbackViews(ViewBase):
    def feedback(self, user: User) -> Screen:
        locale = user.locale
        return Screen(
            text=(
                f"<b>{self._escape(self._text(locale, 'feedback.title'))}</b>\n"
                f"{self._escape(self._text(locale, 'feedback.hint'))}"
            ),
            keyboard=self._keyboard(
                (
                    tuple(
                        self._callback_button(
                            f"{icon} {self._text(locale, f'feedback.kind_{kind.value}')}",
                            FeedbackKindCallback(kind=kind),
                        )
                        for kind, icon in _FEEDBACK_KIND_ICONS.items()
                    ),
                    (self._menu_button(locale),),
                )
            ),
        )

    def feedback_text_prompt(self, user: User) -> Screen:
        return self._feedback_step(user, "feedback.enter_text")

    def feedback_text_invalid(self, user: User) -> Screen:
        return self._feedback_step(user, "feedback.text_invalid")

    def feedback_photo_prompt(self, user: User) -> Screen:
        locale = user.locale
        return Screen(
            text=self._escape(self._text(locale, "feedback.attach_photo")),
            keyboard=self._keyboard(
                (
                    (
                        self._callback_button(
                            self._text(locale, "feedback.skip_photo"),
                            FeedbackActionCallback(action=FeedbackAction.SKIP_PHOTO),
                        ),
                    ),
                    (
                        self._callback_button(
                            self._text(locale, "common.cancel"),
                            FeedbackActionCallback(action=FeedbackAction.CANCEL),
                        ),
                    ),
                )
            ),
        )

    def feedback_preview(self, user: User, draft: FeedbackDraft) -> Screen:
        locale = user.locale
        kind = self._text(locale, f"feedback.kind_{draft.kind.value}")
        photo = self._text(locale, "common.yes" if draft.telegram_file_id else "common.no")
        missing = self._text(locale, "feedback.not_specified")
        display_name = self._escape(user.display_name or missing)
        username = self._escape(f"@{user.username}" if user.username else missing)
        prefix = (
            f"<b>{self._escape(self._text(locale, 'feedback.preview'))}</b>\n\n"
            f"{self._escape(self._text(locale, 'feedback.preview_name'))}: {display_name}\n"
            f"{self._escape(self._text(locale, 'feedback.preview_username'))}: {username}\n\n"
            f"{self._escape(kind)}\n\n"
        )
        suffix = f"\n\n📷 {self._escape(photo)}"
        body_value = draft.body or ""
        body = self._escape(body_value)
        body_limit = _SCREEN_TEXT_LIMIT - len(prefix) - len(suffix)
        if len(body) > body_limit:
            body = f"{split_html_chunks(body_value, limit=body_limit - 1)[0]}…"
        text = f"{prefix}{body}{suffix}"
        return Screen(
            text=text,
            keyboard=self._keyboard(
                (
                    (
                        self._callback_button(
                            f"📨 {self._text(locale, 'feedback.send')}",
                            FeedbackActionCallback(action=FeedbackAction.CONFIRM),
                        ),
                    ),
                    (
                        self._callback_button(
                            self._text(locale, "common.cancel"),
                            FeedbackActionCallback(action=FeedbackAction.CANCEL),
                        ),
                    ),
                )
            ),
        )

    def feedback_notice(self, user: User, key: str) -> Screen:
        return Screen(
            text=self._escape(self._text(user.locale, key)),
            keyboard=self._keyboard(((self._menu_button(user.locale),),)),
        )

    def _feedback_step(self, user: User, key: str) -> Screen:
        locale = user.locale
        return Screen(
            text=self._escape(self._text(locale, key)),
            keyboard=self._keyboard(
                (
                    (
                        self._callback_button(
                            self._text(locale, "common.cancel"),
                            FeedbackActionCallback(action=FeedbackAction.CANCEL),
                        ),
                    ),
                )
            ),
        )
