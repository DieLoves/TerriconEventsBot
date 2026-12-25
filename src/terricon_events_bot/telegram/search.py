from __future__ import annotations

from aiogram import F, Router
from aiogram.dispatcher.event.bases import SkipHandler
from aiogram.enums import ChatType
from aiogram.types import CallbackQuery, Message

from terricon_events_bot.application.catalog import CatalogQuery, CatalogStateStore
from terricon_events_bot.application.search import SearchInput
from terricon_events_bot.domain.catalog import CatalogFilter, CatalogState
from terricon_events_bot.infrastructure.models import User
from terricon_events_bot.telegram.callbacks import NavigationCallback, NavigationView
from terricon_events_bot.telegram.feedback import FeedbackTelegramController
from terricon_events_bot.telegram.rendering import ScreenRenderer
from terricon_events_bot.telegram.views import TelegramViews


class SearchTelegramController:
    """The search mode: it lasts until something is found or the user does anything else.

    Its router comes before all the others. So a query cannot be taken for a reply or a
    broadcast an admin has started earlier, and a button or a command of another section
    ends the mode before that section handles it.
    """

    def __init__(
        self,
        search: SearchInput,
        catalog: CatalogQuery,
        catalog_state: CatalogStateStore,
        renderer: ScreenRenderer,
        views: TelegramViews,
        feedback: FeedbackTelegramController,
    ) -> None:
        self._search = search
        self._catalog = catalog
        self._catalog_state = catalog_state
        self._renderer = renderer
        self._views = views
        self._feedback = feedback

    async def open(self, callback: CallbackQuery, current_user: User) -> None:
        await callback.answer()
        if callback.message is None:
            return
        screen = self._views.onboarding_language()
        if current_user.onboarding_completed:
            await self._feedback.cancel_draft(current_user)
            await self._search.begin(current_user.id)
            screen = self._views.search_prompt(current_user)
        await self._renderer.render(current_user.id, callback.message.chat.id, screen)

    async def leave(self, callback: CallbackQuery, current_user: User) -> None:
        await self._search.finish(current_user.id)
        raise SkipHandler

    async def handle_message(self, message: Message, current_user: User) -> None:
        if not await self._search.is_active(current_user.id):
            raise SkipHandler
        # A command may be the caption of a photo.
        if (message.text or message.caption or "").startswith("/"):
            await self._search.finish(current_user.id)
            raise SkipHandler
        await self._renderer.show_typing(message.chat.id)
        try:
            filters = CatalogFilter.search(message.text or "")
        except ValueError:
            screen = self._views.search_prompt(current_user)
        else:
            page = await self._catalog.list(filters, current_user.locale, 1)
            # The user may have pressed a button meanwhile: the answer must not replace its screen.
            if page.items:
                if not await self._search.finish(current_user.id):
                    return
                state = CatalogState(filters)
                await self._catalog_state.save(current_user.id, state)
                screen = self._views.catalog_list(current_user, state, page)
            else:
                if not await self._search.is_active(current_user.id):
                    return
                screen = self._views.search_empty(current_user, filters)
        await self._renderer.render(current_user.id, message.chat.id, screen, fresh=True)


def build_search_router(controller: SearchTelegramController) -> Router:
    router = Router(name="search")
    router.message.filter(F.chat.type == ChatType.PRIVATE)
    router.callback_query.register(
        controller.open,
        NavigationCallback.filter(F.view == NavigationView.SEARCH),
        F.message.chat.type == ChatType.PRIVATE,
    )
    # The mode belongs to the private chat: buttons of the admin group do not end it.
    router.callback_query.register(controller.leave, F.message.chat.type == ChatType.PRIVATE)
    router.message.register(controller.handle_message)
    return router
