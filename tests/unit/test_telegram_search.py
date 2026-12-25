from __future__ import annotations

# ruff: noqa: RUF001 - assertions repeat the Russian UI texts.
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast
from unittest.mock import AsyncMock, Mock
from zoneinfo import ZoneInfo

import pytest
from aiogram import Bot, Dispatcher, F, Router
from aiogram.exceptions import TelegramAPIError, TelegramNetworkError, TelegramServerError
from aiogram.methods import SendChatAction
from aiogram.types import CallbackQuery, Message
from test_telegram_admin_commands import (
    ADMIN_CHAT_ID,
    PRIVATE_CHAT_ID,
    feed_callback,
    feed_text,
    feed_update,
)
from test_telegram_flow import message_payload

from terricon_events_bot.application.catalog import CatalogQuery, CatalogStateStore
from terricon_events_bot.application.search import SearchInput
from terricon_events_bot.application.users import UserContext, UserService
from terricon_events_bot.domain.catalog import (
    SEARCH_QUERY_LIMIT,
    CatalogFilter,
    CatalogPage,
    CatalogScope,
    CatalogState,
    EventSummary,
)
from terricon_events_bot.domain.enums import EventFormat, Locale, TranslationSource
from terricon_events_bot.infrastructure.assets import AssetResolver
from terricon_events_bot.infrastructure.models import User
from terricon_events_bot.localization import LocalizationCatalog
from terricon_events_bot.telegram.callbacks import (
    AdminTicketAction,
    AdminTicketCallback,
    NavigationCallback,
    NavigationView,
)
from terricon_events_bot.telegram.feedback import FeedbackTelegramController
from terricon_events_bot.telegram.middleware import UserContextMiddleware
from terricon_events_bot.telegram.rendering import Screen, ScreenRenderer
from terricon_events_bot.telegram.search import SearchTelegramController, build_search_router
from terricon_events_bot.telegram.views import TelegramViews

PROJECT_ROOT = Path(__file__).resolve().parents[2]
SEARCH = NavigationCallback(view=NavigationView.SEARCH)


class FakeSearchInput:
    def __init__(self) -> None:
        self.active: set[int] = set()

    async def begin(self, user_id: int) -> None:
        self.active.add(user_id)

    async def is_active(self, user_id: int) -> bool:
        return user_id in self.active

    async def finish(self, user_id: int) -> bool:
        active = user_id in self.active
        self.active.discard(user_id)
        return active


def results(*titles: str) -> CatalogPage:
    return CatalogPage(
        items=tuple(
            EventSummary(
                id=number,
                title=title,
                starts_at=datetime(2030, 1, 1, tzinfo=UTC),
                event_format=EventFormat.OFFLINE,
                categories=(),
                translation_source=TranslationSource.OFFICIAL,
            )
            for number, title in enumerate(titles, start=1)
        ),
        page=1,
        pages=1,
        total=len(titles),
        stale=False,
    )


class Application:
    """The search router in front of one that records what reaches the other routers."""

    def __init__(self, tmp_path: Path, *, onboarding: bool = True) -> None:
        user = User(id=1, telegram_id=100, locale=Locale.RU, onboarding_completed=onboarding)
        users = Mock(spec=UserService)
        users.resolve = AsyncMock(return_value=UserContext(user, is_admin=True))
        localizations = LocalizationCatalog.load(PROJECT_ROOT / "locales")
        self.input = FakeSearchInput()
        self.catalog = Mock(spec=CatalogQuery)
        self.catalog.list = AsyncMock(return_value=results("Python meetup"))
        self.states = Mock(spec=CatalogStateStore)
        self.states.save = AsyncMock()
        self.renderer = Mock(spec=ScreenRenderer)
        self.renderer.render = AsyncMock(return_value=10)
        self.renderer.show_typing = AsyncMock()
        self.feedback = Mock(spec=FeedbackTelegramController)
        self.feedback.cancel_draft = AsyncMock()
        self.passed: list[str | None] = []
        root = Router(name="application-test")
        middleware = UserContextMiddleware(cast(UserService, users), localizations)
        root.message.outer_middleware(middleware)
        root.callback_query.outer_middleware(middleware)
        root.include_router(
            build_search_router(
                SearchTelegramController(
                    cast(SearchInput, self.input),
                    cast(CatalogQuery, self.catalog),
                    cast(CatalogStateStore, self.states),
                    cast(ScreenRenderer, self.renderer),
                    TelegramViews(
                        localizations, AssetResolver(tmp_path), timezone=ZoneInfo("Asia/Almaty")
                    ),
                    cast(FeedbackTelegramController, self.feedback),
                )
            )
        )
        other = Router(name="other")

        @other.message(F.text | F.photo)
        async def message(message: Message) -> None:
            self.passed.append(message.text)

        @other.callback_query()
        async def callback(callback: CallbackQuery) -> None:
            self.passed.append(callback.data)

        root.include_router(other)
        self.dispatcher = Dispatcher()
        self.dispatcher.include_router(root)

    @property
    def screen(self) -> Screen:
        return cast(Screen, self.renderer.render.await_args.args[2])

    def labels(self) -> list[str]:
        return [button.text for row in self.screen.keyboard.inline_keyboard for button in row]


async def test_query_shows_results_once_and_leaves_the_mode(tmp_path: Path) -> None:
    app = Application(tmp_path)

    await feed_callback(app.dispatcher, SEARCH, chat_id=PRIVATE_CHAT_ID)
    assert app.screen.text.startswith("<b>🔎 Поиск</b>")
    assert app.labels() == ["Отмена"]
    app.feedback.cancel_draft.assert_awaited_once()

    await feed_text(app.dispatcher, "  python \n <b> ")
    filters = CatalogFilter.search("python <b>")
    assert app.catalog.list.await_args.args == (filters, Locale.RU, 1)
    app.states.save.assert_awaited_once_with(1, CatalogState(filters))
    assert app.renderer.render.await_args.kwargs == {"fresh": True}
    assert "«python &lt;b&gt;»" in app.screen.text and "Python meetup" in app.screen.text
    assert app.labels() == ["1. Python meetup", "🔎 Новый запрос", "🏠 В меню"]

    await feed_text(app.dispatcher, "a reply to the admin")
    assert app.passed == ["a reply to the admin"]
    assert app.catalog.list.await_count == 1


async def test_query_is_acknowledged_before_the_search_starts(tmp_path: Path) -> None:
    app = Application(tmp_path)
    steps = Mock()
    steps.attach_mock(app.renderer.show_typing, "typing")
    steps.attach_mock(app.catalog.list, "search")
    steps.attach_mock(app.renderer.render, "render")

    await feed_text(app.dispatcher, "not a query")
    assert steps.mock_calls == []

    await app.input.begin(1)
    await feed_text(app.dispatcher, "python")

    assert [name for name, *_ in steps.mock_calls] == ["typing", "search", "render"]
    app.renderer.show_typing.assert_awaited_once_with(PRIVATE_CHAT_ID)


@pytest.mark.parametrize("error", [None, TelegramNetworkError, TelegramServerError])
async def test_typing_is_optional_and_never_holds_the_answer(
    error: type[TelegramAPIError] | None,
) -> None:
    bot = Mock(spec=Bot)
    method = SendChatAction(chat_id=5, action="typing")
    bot.send_chat_action = AsyncMock(
        side_effect=error(method=method, message="unavailable") if error else None
    )

    await ScreenRenderer(cast(Bot, bot), Mock()).show_typing(5)

    call = bot.send_chat_action.await_args.kwargs
    assert (call["chat_id"], call["action"]) == (5, "typing")
    assert call["request_timeout"] <= 2


async def test_empty_result_waits_for_another_query(tmp_path: Path) -> None:
    app = Application(tmp_path)
    await app.input.begin(1)
    app.catalog.list.return_value = results()

    await feed_text(app.dispatcher, "nothing")
    assert "ничего не нашлось" in app.screen.text
    assert app.labels() == ["Отмена"]
    app.states.save.assert_not_awaited()

    app.catalog.list.return_value = results("Python meetup")
    await feed_text(app.dispatcher, "python")
    assert "Python meetup" in app.screen.text
    assert app.passed == []


@pytest.mark.parametrize(
    "data",
    [
        NavigationCallback(view=NavigationView.MENU),
        AdminTicketCallback(ticket_id=7, action=AdminTicketAction.REPLY),
    ],
)
async def test_any_other_button_leaves_the_mode_and_still_works(tmp_path: Path, data: Any) -> None:
    app = Application(tmp_path)
    await app.input.begin(1)

    await feed_callback(app.dispatcher, data, chat_id=PRIVATE_CHAT_ID)
    await feed_text(app.dispatcher, "an answer")

    assert app.passed == [data.pack(), "an answer"]
    app.catalog.list.assert_not_awaited()


@pytest.mark.parametrize("command", ["/start", "/broadcast"])
async def test_any_command_leaves_the_mode_and_keeps_its_meaning(
    tmp_path: Path, command: str
) -> None:
    app = Application(tmp_path)
    await app.input.begin(1)

    await feed_text(app.dispatcher, command)

    assert app.passed == [command]
    assert not app.input.active


async def test_message_in_the_admin_chat_is_not_a_query(tmp_path: Path) -> None:
    app = Application(tmp_path)
    await app.input.begin(1)

    await feed_text(app.dispatcher, "an answer", chat_id=ADMIN_CHAT_ID)

    assert app.passed == ["an answer"]
    app.catalog.list.assert_not_awaited()


async def test_button_in_the_admin_chat_does_not_leave_the_mode(tmp_path: Path) -> None:
    app = Application(tmp_path)
    await app.input.begin(1)
    button = AdminTicketCallback(ticket_id=7, action=AdminTicketAction.VIEW)

    await feed_callback(app.dispatcher, button, chat_id=ADMIN_CHAT_ID)
    await feed_text(app.dispatcher, "python")

    # Otherwise the query would go to the author of the ticket being answered.
    assert app.passed == [button.pack()]
    assert "Python meetup" in app.screen.text


@pytest.mark.parametrize("found", [("Python meetup",), ()])
async def test_answer_does_not_replace_the_screen_after_the_user_has_left(
    tmp_path: Path, found: tuple[str, ...]
) -> None:
    app = Application(tmp_path)
    await app.input.begin(1)

    async def leave_meanwhile(*_: object) -> CatalogPage:
        await feed_callback(
            app.dispatcher, NavigationCallback(view=NavigationView.MENU), chat_id=PRIVATE_CHAT_ID
        )
        return results(*found)

    app.catalog.list.side_effect = leave_meanwhile

    await feed_text(app.dispatcher, "python")

    app.states.save.assert_not_awaited()
    app.renderer.render.assert_not_awaited()


async def test_command_under_a_photo_leaves_the_mode(tmp_path: Path) -> None:
    app = Application(tmp_path)
    await app.input.begin(1)
    message = message_payload()
    message.pop("text", None)
    message["caption"] = "/start"
    message["photo"] = [{"file_id": "1", "file_unique_id": "1", "width": 1, "height": 1}]

    await feed_update(app.dispatcher, {"message": message})

    assert app.passed == [None]
    assert not app.input.active


def test_results_that_disappeared_offer_a_new_query_instead_of_asking_for_text(
    tmp_path: Path,
) -> None:
    views = TelegramViews(
        LocalizationCatalog.load(PROJECT_ROOT / "locales"),
        AssetResolver(tmp_path),
        timezone=ZoneInfo("Asia/Almaty"),
    )
    user = User(id=1, telegram_id=100, locale=Locale.RU)

    screen = views.catalog_list(user, CatalogState(CatalogFilter.search("python")), results())

    # The mode is off here: a typed query would go elsewhere.
    assert "Напишите" not in screen.text
    labels = [button.text for row in screen.keyboard.inline_keyboard for button in row]
    assert labels == ["🔎 Новый запрос", "🏠 В меню"]


async def test_photo_instead_of_a_query_repeats_the_question(tmp_path: Path) -> None:
    app = Application(tmp_path)
    await app.input.begin(1)
    message = message_payload()
    message["photo"] = [{"file_id": "1", "file_unique_id": "1", "width": 1, "height": 1}]

    await feed_update(app.dispatcher, {"message": message})

    assert app.passed == []
    assert app.screen.text.startswith("<b>🔎 Поиск</b>")
    assert app.input.active


async def test_search_needs_a_finished_onboarding(tmp_path: Path) -> None:
    app = Application(tmp_path, onboarding=False)

    await feed_callback(app.dispatcher, SEARCH, chat_id=PRIVATE_CHAT_ID)

    assert app.screen.text.startswith("Выберите язык интерфейса.")
    assert not app.input.active


def test_search_filter_keeps_a_short_clean_query_and_requires_it() -> None:
    long = CatalogFilter.search("я" * 1000)
    state = CatalogState(CatalogFilter.search(" a\x00b\n c "), page=2)

    assert long.query is not None and len(long.query) == SEARCH_QUERY_LIMIT
    assert state.filters.query == "a b c"
    assert state.filters.scope is CatalogScope.SEARCH
    assert CatalogState.from_data(state.to_data()) == state
    with pytest.raises(ValueError, match="query"):
        CatalogFilter.search(" \n\x00")
